"""Part 06 scenarios and destructive-operation boundaries; no real agent CLI runs."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

from helpers import RepoTest, sh
from grow import claims, common, harness, ready, trees


class TreesTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.previous_cwd = os.getcwd()
        os.chdir(self.repo)
        self.root = self.tmp / "trees"
        self.events = self.tmp / "events.jsonl"
        self.fake = self.tmp / "fake_tool.py"
        self.fake.write_text(
            "import json, os, pathlib, signal, sys\n"
            "mode, events, brief, model, effort, operation = sys.argv[1:]\n"
            "text = sys.stdin.read()\n"
            "assert pathlib.Path(brief).read_text() == text\n"
            "with open(events, 'a') as log:\n"
            "    log.write(json.dumps(dict(cwd=os.getcwd(), prompt=text, model=model, "
            "effort=effort, operation=operation)) + '\\n')\n"
            "if mode == 'limit': print('FAKE USAGE LIMIT', flush=True)\n"
            "if mode == 'wait': signal.pause()\n", encoding="utf-8")
        self.config = {"treesRoot": str(self.root), "diskReservePct": 0,
                       "maxLoadPerCpu": 100000, "memReservePct": 0, "treeComfortGiB": 4}
        self.commit(self.repo, {".grow/config.json": json.dumps(self.config),
                                ".grow/models.json": json.dumps(self.tools()),
                                "docs/guide.md": "Guide\n", "scripts/check.py": "pass\n",
                                "src/feature.py": "value = 1\n"}, "setup")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        # No process-table assumptions about the host running this test suite.
        self.process_probe = patch.object(trees, "processes_inside", return_value=False)
        self.process_probe.start()
        self.clock = patch.object(trees, "now", return_value=2000000000)
        self.clock.start()

    def tearDown(self):
        for child in list(harness._children.values()):
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        harness._children.clear()
        self.clock.stop()
        self.process_probe.stop()
        os.chdir(self.previous_cwd)
        super().tearDown()

    def tools(self, first: str = "done") -> list[dict]:
        def entry(name, mode):
            cmd = [sys.executable, str(self.fake), mode, str(self.events),
                   "{brief_file}", "{model}", "{effort}"]
            return {"name": name, "model": name + "-model", "effort": "high",
                    "start": cmd + ["start"], "resume": cmd + ["resume"],
                    "limitPatterns": ["FAKE USAGE LIMIT"]}
        return [entry("first", first), entry("second", "done")]

    def run_cmd(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = trees.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def assert_ok(self, *argv: str) -> str:
        code, output = self.run_cmd(*argv)
        self.assertEqual(code, 0, output)
        return output

    def create(self, name="package", launch=False, *extra):
        self.assert_ok("launch" if launch else "tree", name, "--item", name + "-item", *extra)
        return self.root / name

    def finish(self, name="package"):
        record = trees.load_agent(name, str(self.repo))
        if record.get("pid"):
            harness._children[record["pid"]].wait(timeout=5)
        return record

    def push_change(self, tree, content="value = 2\n"):
        tip = self.commit(tree, {"src/feature.py": content}, "package change")
        branch = sh("git", "branch", "--show-current", cwd=tree)
        sh("git", "push", "-q", "origin", branch, cwd=tree)
        return tip

    def remote_ref(self, ref):
        return sh("git", "ls-remote", str(self.remote), ref, cwd=self.repo)

    def land(self, name="package"):
        sh("git", "merge", "-q", "--ff-only", name, cwd=self.repo)
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)

    def state(self, name="package", cwd=None):
        ctx = claims.Ctx(str(cwd or self.repo))
        self.assertTrue(claims.fetch(ctx, "branches", "refs/claims/*", "refs/handoffs/*", "refs/proofs/*"))
        return claims.claim_state({"branch": name}, ctx.cwd)

    def test_S_06_1_handoff_checks_first(self):
        checks = [
            {"id": "format", "tier": "fast", "cmd": [sys.executable, "-c",
             "from pathlib import Path; import sys; sys.exit('format error') if 'BAD' in Path('src/feature.py').read_text() else None"]},
            {"id": "independent", "tier": "fast", "cmd": [sys.executable, "-c", "raise SystemExit('static error')"]},
            {"id": "server", "tier": "server", "cmd": [sys.executable, "-c", "raise SystemExit('must not run')"]},
        ]
        self.commit(self.repo, {".grow/checks.json": json.dumps(checks)}, "checks")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        tree = self.create()
        self.push_change(tree, "BAD\n")
        code, output = self.run_cmd("handoff", "--branch", "package", "--friction", "none")
        self.assertEqual(code, 1, output)
        self.assertIn("format error", output)
        self.assertIn("static error", output)
        self.assertNotIn("must not run", output)
        self.assertEqual(self.remote_ref("refs/handoffs/*"), "")
        self.assertEqual(self.remote_ref("refs/proofs/*"), "")

    def test_S_06_2_handoff_replaced(self):
        tree = self.create()
        x = self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.assertEqual(self.state(), "handed off")
        record = common.read_record(f"refs/handoffs/{x}", str(self.repo))
        self.assertEqual(record["friction"], "none")
        self.assertEqual(record["at"], 2000000000)
        self.assertEqual(common.rev(f"refs/handoffs/{x}^", str(self.repo)), x)
        y = self.push_change(tree, "value = 3\n")
        self.assert_ok("handoff", "--branch", "package", "--friction", "repeated a check")
        self.assertEqual(self.state(), "handed off")
        self.assertEqual(self.remote_ref(f"refs/handoffs/{x}"), "")
        self.assertIn(f"refs/handoffs/{y}", self.remote_ref("refs/handoffs/*"))
        other = self.clone("other-machine")
        self.assertEqual(self.state(cwd=other), "handed off")
        self.assertFalse(trees.valid_handoff("package", x, str(other)))
        self.assertEqual(trees.claim_state({"branch": "package"}, str(other)), "handed off")

    def test_S_06_3_resume_withdraws_handoff(self):
        tree = self.create(launch=True)
        self.finish()
        tip = self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.assert_ok("resume", "package", "fix the review finding")
        self.finish()
        self.assertEqual(self.state(), "working")
        self.assertEqual(self.remote_ref(f"refs/handoffs/{tip}"), "")
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        self.assertEqual(events[-1]["operation"], "resume")
        self.assertIn("fix the review finding", events[-1]["prompt"])

    def test_S_06_4_brief_refuses_full_proof(self):
        brief = self.tmp / "brief.md"
        brief.write_text("Work the package.\npython3 scripts/grow.py ready\n")
        code, output = self.run_cmd("launch", "package", "--item", "package-item", "--brief-file", str(brief))
        self.assertEqual(code, 1, output)
        self.assertIn("brief:2:", output)
        self.assertIn("ready command", output)
        self.assertFalse((self.root / "package").exists())
        self.assertEqual(self.remote_ref("refs/claims/*"), "")
        self.assertFalse(self.events.exists())

    def test_S_06_5_unmanaged_tree_kept(self):
        unmanaged = self.root / "manual"
        unmanaged.parent.mkdir()
        sh("git", "worktree", "add", "-q", "-b", "manual", str(unmanaged), "main", cwd=self.repo)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertIn("unmanaged worktree", output.getvalue())
        self.assertIn(str(unmanaged), output.getvalue())
        self.assertTrue(unmanaged.exists())
        self.assertTrue(common.rev("manual", str(self.repo)))

    def test_S_06_6_finished_tree_removed(self):
        tree = self.create()
        tip = self.push_change(tree)
        claim = self.remote_ref("refs/claims/package-item")
        self.land()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        text = output.getvalue()
        self.assertLess(text.index("reclaim rename package into .reclaiming/"), text.index("reclaim deleted package"))
        self.assertFalse(tree.exists())
        self.assertEqual(list((self.root / ".reclaiming").iterdir()), [])
        self.assertEqual(common.rev("package", str(self.repo)), tip)
        self.assertIn("refs/heads/package", self.remote_ref("refs/heads/package"))
        self.assertEqual(self.remote_ref("refs/claims/package-item"), claim)
        record = trees.load_agent("package", str(self.repo))
        self.assertEqual(record["reclaimedAt"], 2000000000)

    def test_S_06_7_usage_limit_fallback(self):
        self.commit(self.repo, {".grow/models.json": json.dumps(self.tools("limit"))}, "fake limits")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        tree = self.create(launch=True)
        self.finish()
        tip = self.push_change(tree)
        note = tree / ".grow" / "private" / "progress.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("Completed step one; next check the edge case.\n")
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.assert_ok("agents", "--watch")
        record = self.finish()
        self.assertEqual(record["harness"], "second")
        self.assertEqual(record["model"], "second-model")
        self.assertEqual(common.rev("HEAD", str(tree)), tip)
        self.assertEqual(self.state(), "working")
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        self.assertEqual([e["operation"] for e in events], ["start", "start"])
        self.assertEqual(pathlib.Path(events[-1]["cwd"]), tree.resolve())
        self.assertIn("Completed step one", events[-1]["prompt"])
        self.assertIn("next check the edge case", events[-1]["prompt"])
        self.assertIn("pushed branch", events[-1]["prompt"])

    def test_docs_tree_is_sparse_and_skips_installs(self):
        marker = self.tmp / "installed"
        self.config["treeSetup"] = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        self.commit(self.repo, {".grow/config.json": json.dumps(self.config)}, "setup command")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        docs = self.create("docs", False, "--class", "docs")
        self.assertTrue((docs / "docs/guide.md").exists())
        self.assertTrue((docs / "scripts/check.py").exists())
        self.assertFalse((docs / "src/feature.py").exists())
        self.assertFalse(marker.exists())
        self.create("code")
        self.assertTrue(marker.exists())

    def test_claim_transaction_has_no_partial_acquisition(self):
        self.assertEqual(claims.main(["claim", "busy", "--branch", "another", "--note", "held"]), 0)
        code, output = self.run_cmd("tree", "package", "--item", "free", "busy")
        self.assertEqual(code, 1, output)
        self.assertIn("busy is held", output)
        self.assertEqual(self.remote_ref("refs/claims/free"), "")
        self.assertFalse((self.root / "package").exists())

    def test_brief_word_budget_and_self_submit_reason(self):
        self.commit(self.repo, {".grow/budgets.json": json.dumps({"briefWords": 3})}, "small budget")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        code, output = self.run_cmd("launch", "package", "--item", "one")
        self.assertEqual(code, 1, output)
        self.assertIn("exceeds 3", output)
        code, output = self.run_cmd("launch", "package", "--item", "one", "--role", "self-submit")
        self.assertEqual(code, 1, output)
        self.assertIn("--reason", output)
        brief = self.tmp / "short.md"
        brief.write_text("grow ready\n")
        self.assert_ok("launch", "package", "--item", "one", "--role", "self-submit", "--reason", "urgent fix",
                       "--brief-file", str(brief))
        self.finish()

    def test_add_items_withdraws_and_preserves_claims(self):
        tree = self.create()
        self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.assert_ok("agents", "add", "package", "--item", "second-item")
        record = self.finish()
        self.assertEqual(record["items"], ["package-item", "second-item"])
        self.assertEqual(self.state(), "working")
        self.assertIn("refs/claims/second-item", self.remote_ref("refs/claims/second-item"))

    def test_sweep_keeps_unknown_dirty_unpushed_and_busy_trees(self):
        tree = self.create()
        self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        for probe in (None, True):
            with self.subTest(probe=probe), patch.object(trees, "processes_inside", return_value=probe):
                self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
                self.assertTrue(tree.exists())
        (tree / "untracked.txt").write_text("unfinished\n")
        self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertTrue(tree.exists())
        self.commit(tree, {"src/feature.py": "value = 99\n"}, "not pushed")
        self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertTrue(tree.exists())

    def test_cleanup_retries_after_process_stops_and_prunes_receipts(self):
        tree = self.create()
        tip = self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.land()
        proofs = common.state_dir(str(self.repo)) / "proofs"
        proofs.mkdir()
        (proofs / f"{tip}.json").write_text(json.dumps({"head": tip, "tree": common.rev("HEAD", str(tree))}))
        with patch.object(trees, "processes_inside", return_value=True):
            code, output = self.run_cmd("cleanup", "package")
        self.assertEqual(code, 4, output)
        self.assertIn("remove tree failed", output)
        self.assertTrue(tree.exists())
        self.assertFalse(trees.agent_path("package", str(self.repo)).exists())
        self.assertTrue(trees.agent_path("package", str(self.repo), True).exists())
        self.assert_ok("cleanup", "package")
        self.assertFalse(tree.exists())
        self.assertIsNone(common.rev("refs/heads/package", str(self.repo)))
        self.assertEqual(self.remote_ref("refs/heads/package"), "")
        self.assertEqual(self.remote_ref("refs/handoffs/*"), "")
        self.assertEqual(list(proofs.iterdir()), [])
        self.assertTrue(self.remote_ref("refs/claims/package-item"))
        self.assert_ok("cleanup")

    def test_handoff_checks_merged_fresh_main_and_never_server(self):
        checks = [{"id": "format", "cmd": [sys.executable, "-c",
                   "from pathlib import Path; assert Path('fresh.txt').read_text() == 'fresh\\n'"]},
                  {"id": "server", "tier": "server", "cmd": ["missing-server-tool"]}]
        self.commit(self.repo, {".grow/checks.json": json.dumps(checks)}, "checks")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        tree = self.create()
        tip = self.push_change(tree)
        other = self.clone("other-machine")
        self.commit(other, {"fresh.txt": "fresh\n"}, "fresh main")
        sh("git", "push", "-q", "origin", "main", cwd=other)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        self.assertEqual(common.rev(f"refs/handoffs/{tip}^", str(self.repo)), tip)
        self.assertFalse((tree / "fresh.txt").exists())
        self.assertEqual(self.remote_ref("refs/proofs/*"), "")

    def test_handoff_guards_without_plan_and_required_friction(self):
        tree = self.create()
        self.commit(tree, {".grow/patterns.json": json.dumps({"fixture": "forbidden-fixture-token"}),
                           "bad.txt": "forbidden-fixture-token\n"}, "unsafe fixture")
        sh("git", "push", "-q", "origin", "package", cwd=tree)
        code, output = self.run_cmd("handoff", "--branch", "package", "--friction", "none")
        self.assertEqual(code, 1, output)
        self.assertIn("fixture", output)
        self.assertEqual(self.remote_ref("refs/handoffs/*"), "")
        code, output = self.run_cmd("handoff", "--branch", "package", "--friction", " ")
        self.assertEqual(code, 1, output)
        self.assertIn("non-empty --friction", output)

    def test_fallback_keeps_unpushed_work_and_does_not_restart(self):
        self.commit(self.repo, {".grow/models.json": json.dumps(self.tools("limit"))}, "fake limits")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        tree = self.create(launch=True)
        self.finish()
        self.commit(tree, {"new.txt": "unpublished\n"}, "not pushed")
        code, output = self.run_cmd("agents", "--watch")
        self.assertEqual(code, 1, output)
        self.assertIn("unpushed work", output)
        self.assertEqual(len(self.events.read_text().splitlines()), 1)

    def test_resume_recreates_reclaimed_tree(self):
        tree = self.create()
        self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        note = tree / ".grow/private/progress.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("Saved before reclamation.\n")
        self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertFalse(tree.exists())
        self.assert_ok("resume", "package", "continue")
        self.finish()
        self.assertTrue(tree.exists())
        self.assertIn("Saved before reclamation", json.loads(self.events.read_text().splitlines()[-1])["prompt"])

    def test_package_membership_from_main_and_single_tree(self):
        item = "---\nid: first-item\nplan: plan/package\nwho: agent\nstate: open\nneeds: []\n---\nDone when: complete.\n"
        self.commit(self.repo, {"work/open/first-item.md": item}, "package item")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.assert_ok("tree", "first", "--package", "plan/package")
        code, output = self.run_cmd("tree", "second", "--package", "plan/package")
        self.assertEqual(code, 1, output)
        self.assertIn("already has a tree", output)

    def test_explicit_items_cannot_split_a_package_between_trees(self):
        files = {}
        for item in ("first-item", "second-item"):
            files[f"work/open/{item}.md"] = (f"---\nid: {item}\nplan: plan/package\nwho: agent\n"
                                            "state: open\nneeds: []\npaths: [src]\n---\nDone when: complete.\n")
        self.commit(self.repo, files, "package items")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.assert_ok("tree", "first", "--item", "first-item")
        code, output = self.run_cmd("tree", "second", "--item", "second-item")
        self.assertEqual(code, 1, output)
        self.assertIn("already has a tree", output)
        claim = common.read_record("refs/claims/first-item", str(self.repo))
        self.assertEqual(claim["paths"], ["src"])

    def test_reclaim_delete_failure_retains_recovery_record_and_retries(self):
        tree = self.create()
        self.push_change(tree)
        self.land()
        real_git = trees.git

        def fail_delete(*args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                import subprocess
                return subprocess.CompletedProcess(args, 1, "", "injected delete failure")
            return real_git(*args, **kwargs)

        with patch.object(trees, "git", side_effect=fail_delete):
            self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 4)
        record = trees.load_agent("package", str(self.repo))
        self.assertFalse(tree.exists())
        destination = pathlib.Path(record["reclaiming"])
        self.assertTrue(destination.exists())
        self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertFalse(destination.exists())
        self.assertTrue(common.rev("package", str(self.repo)))

    def test_cleanup_helper_after_commits_reach_parent_branch(self):
        parent = self.create("parent")
        helper = self.create("helper")
        self.commit(helper, {"helper.txt": "helper change\n"}, "helper change")
        sh("git", "merge", "-q", "--ff-only", "helper", cwd=parent)
        record = trees.load_agent("helper", str(self.repo))
        record["helperOf"] = "parent"
        trees.write_json(trees.agent_path("helper", str(self.repo)), record)
        self.assert_ok("cleanup", "helper")
        self.assertFalse(helper.exists())
        self.assertTrue(parent.exists())
        self.assertIsNone(common.rev("refs/heads/helper", str(self.repo)))

    def test_invalid_proof_does_not_override_valid_handoff(self):
        tree = self.create()
        tip = self.push_change(tree)
        self.assert_ok("handoff", "--branch", "package", "--friction", "none")
        ctx = claims.Ctx(str(self.repo))
        proof = common.make_record({"head": tip, "passed": False}, tip, str(self.repo))
        self.assertTrue(claims.push(ctx, [(f"refs/proofs/{tip}", proof, "")]))
        self.assertEqual(trees.claim_state({"branch": "package"}, str(self.repo)), "handed off")

    def test_stop_signals_only_the_recorded_fake_agent(self):
        self.commit(self.repo, {".grow/models.json": json.dumps(self.tools("wait"))}, "waiting fake")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.create(launch=True)
        record = trees.load_agent("package", str(self.repo))
        self.assertTrue(harness.alive(record["pid"]))
        self.assert_ok("stop", "package")
        harness._children[record["pid"]].wait(timeout=5)
        self.assertFalse(harness.alive(record["pid"]))

    def test_admission_refusal_creates_no_claim_or_tree(self):
        self.config["maxAgents"] = 0
        self.commit(self.repo, {".grow/config.json": json.dumps(self.config)}, "no room")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        code, output = self.run_cmd("launch", "package", "--item", "one")
        self.assertEqual(code, 1, output)
        self.assertIn("maxAgents ceiling", output)
        self.assertFalse(trees.agent_path("package", str(self.repo)).exists())
        self.assertEqual(self.remote_ref("refs/claims/*"), "")

    def test_corrupt_agent_record_is_reported_and_never_reclaimed(self):
        tree = self.create()
        self.push_change(tree)
        self.land()
        path = trees.agent_path("package", str(self.repo))
        record = trees.read_json(path)
        record["pid"] = "unknown"
        trees.write_json(path, record)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(trees.sweep(str(self.repo), free_bytes=0), 0)
        self.assertIn("unknown agent record", output.getvalue())
        self.assertTrue(tree.exists())

    def test_cleanup_refresh_failure_names_step_and_returns_four(self):
        with patch.object(trees, "refresh", side_effect=common.GrowError("offline", 2)):
            code, output = self.run_cmd("cleanup")
        self.assertEqual(code, 4, output)
        self.assertIn("refresh records failed", output)


if __name__ == "__main__":
    unittest.main()
