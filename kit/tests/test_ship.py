"""Part 07 scenarios and proof, admission, recovery, and transport boundaries."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import signal
import sys
import unittest
from unittest.mock import patch

from helpers import RepoTest
from helpers import sh
from grow import claims, common, queue, queue_client, queue_hosted, ready, ship, trees


class ShipTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.previous_cwd = os.getcwd()
        os.chdir(self.repo)
        self.clock = 1_800_000_000
        self.ticks = 0.0
        self.counter = self.tmp / "ready-runs"
        self.config = {"queueHost": "local", "queueRepo": str(self.remote), "pollSeconds": 1,
                       "queueWaitMinutes": 1, "queueCiCommand": [sys.executable, "ci/check.py"],
                       "gatherCap": 3, "appendOnly": ["LOG.md"], "afterPollSeconds": 5}
        self.check_code = "pass"
        self.setup_checks("pass")
        self.base = common.rev("main", str(self.repo))
        self.q = queue.Queue(self.remote)
        for attribute, value in (("time", lambda: self.clock), ("monotonic", lambda: self.ticks), ("sleep", self.advance)):
            patcher = patch.object(ship, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        os.chdir(self.previous_cwd)
        super().tearDown()

    def advance(self, seconds):
        self.ticks += seconds
        self.clock += int(seconds)

    def setup_checks(self, code, ci="pass\n", extra=None):
        checks = [{"id": "bundle", "tier": "server", "cmd": [sys.executable, "-c",
                   f"from pathlib import Path; Path({str(self.counter)!r}).open('a').write('run\\n'); " + code]}]
        files = {".grow/config.json": json.dumps(self.config), ".grow/checks.json": json.dumps(checks),
                 ".grow/policy-files.json": json.dumps(["ci/check.py"]), "ci/check.py": ci,
                 "LOG.md": "Log\n- 2026-12-01 initial\n"}
        files.update(extra or {})
        self.commit(self.repo, files, "configure checks")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.base = common.rev("main", str(self.repo))

    def input(self, branch, files=None, start=None, after=(), position=None, bundle=None, machine=None, claim=True):
        sh("git", "switch", "-q", "-c", branch, start or self.base, cwd=self.repo)
        tip = self.commit(self.repo, files or {f"src/{branch}.py": f"{branch!r}\n"}, "package " + branch)
        sh("git", "push", "-q", "origin", branch, cwd=self.repo)
        ctx = claims.Ctx(str(self.repo))
        holder = machine or ctx.me
        if claim:
            record = {"by": holder, "orchestrator": holder, "session": "session-" + branch,
                      "branch": branch, "after": list(after), "at": self.clock, "nudges": []}
            if position is not None:
                record["position"] = position
            if bundle:
                record["bundle"] = bundle
            self.assertTrue(claims.push(ctx, [(f"refs/claims/{branch}", common.make_record(record, self.base, str(self.repo)), "")]))
        self.handoff(branch, tip, holder)
        return tip

    def handoff(self, branch, tip, holder=None):
        record = {"kind": "handoff", "branch": branch, "head": tip, "by": holder or common.machine_id(),
                  "session": "session-" + branch, "at": self.clock, "friction": "none"}
        self.assertTrue(claims.push(claims.Ctx(str(self.repo)), [
            (f"refs/handoffs/{tip}", common.make_record(record, tip, str(self.repo)), "")]))

    def run_ship(self, *argv, worker=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ship.main((["--_worker"] if worker else []) + list(argv))
        return code, out.getvalue()

    def assert_ship(self, *argv):
        code, output = self.run_ship(*argv)
        self.assertEqual(code, 0, output)
        return output

    def runs(self):
        return len(self.counter.read_text().splitlines()) if self.counter.exists() else 0

    def test_S_07_1_single_branch_needs_reason(self):
        self.input("a")
        code, output = self.run_ship("delivery", "a")
        self.assertEqual(code, 1, output)
        self.assertIn("--only --reason or more inputs", output)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.q.records(), [])

    def test_S_07_2_migration_ships_alone(self):
        self.input("a")
        self.input("migration", {"migrations/001-new.sql": "select 1;\n"})
        code, output = self.run_ship("delivery", "a", "migration")
        self.assertEqual(code, 1, output)
        self.assertIn("must ship alone: migration", output)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.q.records(), [])

    def test_S_07_3_rewritten_input_refused_before_checks(self):
        old = self.input("a")
        self.input("b")
        sh("git", "switch", "-q", "-C", "a", self.base, cwd=self.repo)
        new = self.commit(self.repo, {"src/new.py": "'rewritten'\n"})
        sh("git", "push", "-q", "--force", "origin", "a", cwd=self.repo)
        self.assertFalse(ship.ancestor(old, new, str(self.repo)))
        code, output = self.run_ship("delivery", "a", "b")
        self.assertEqual(code, 1, output)
        self.assertIn("history was rewritten", output)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.q.records(), [])

    def test_S_07_4_ready_once_on_ordered_bundle(self):
        self.setup_checks("assert all(Path('src/' + n + '.py').exists() for n in ('a', 'b', 'c'))")
        tips = [self.input(n) for n in ("a", "b", "c")]
        real = ready.ready_in
        with patch.object(ready, "ready_in", wraps=real) as prove:
            self.assert_ship("delivery", "a", "b", "c", "--no-follow")
        self.assertEqual(prove.call_count, 1)
        call = prove.call_args.args
        self.assertEqual(call[1], self.base)
        self.assertEqual(call[2], list(zip(("a", "b", "c"), tips)))
        self.assertEqual(self.runs(), 1)
        request = self.q.get("delivery")
        self.assertEqual(request["inputs"], tips)
        self.assertEqual(request["branches"], ["a", "b", "c"])
        for i, tip in enumerate(tips, 1):
            self.assertEqual(common.rev(f"refs/queue/inputs/delivery/{i}", str(self.remote)), tip)
        job = queue.read_json(common.state_dir(str(self.repo)) / "ship/delivery.json")
        self.assertEqual(job["proof"]["inputs"], tips)
        self.assertNotIn(job["proof"]["head"], tips)
        with self.assertRaises(common.GrowError):
            ship.verify(job["proof"], list(reversed(list(zip(("a", "b", "c"), tips)))), self.base, str(self.repo))

    def test_S_07_5_drop_culprit_keep_claim_and_branch(self):
        self.setup_checks("import sys; sys.exit('src/b.py broke') if Path('src/b.py').exists() else None")
        tips = [self.input(n) for n in ("a", "b", "c")]
        old_claim = common.read_record("refs/claims/b", str(self.repo))
        output = self.assert_ship("delivery", "a", "b", "c", "--auto-drop", "--no-follow")
        self.assertIn("dropped b", output)
        self.assertEqual(self.runs(), 2)
        self.assertEqual(self.q.get("delivery")["inputs"], [tips[0], tips[2]])
        self.assertEqual(common.rev("refs/heads/b", str(self.remote)), tips[1])
        claim = common.read_record("refs/claims/b", str(self.repo))
        for key in ("by", "session", "branch", "after"):
            self.assertEqual(claim[key], old_claim[key])
        self.assertIn("dropped b", claim["nudges"][-1]["note"])
        self.assertIsNotNone(common.rev(f"refs/handoffs/{tips[1]}", str(self.remote)))

    def test_S_07_6_ambiguous_failure_stops_without_dropping(self):
        self.setup_checks("import sys; sys.exit('src/a.py and src/c.py broke')")
        for name in ("a", "b", "c"):
            self.input(name)
        before = {name: common.rev(f"refs/claims/{name}", str(self.repo)) for name in ("a", "b", "c")}
        code, output = self.run_ship("delivery", "a", "b", "c", "--auto-drop")
        self.assertEqual(code, 1, output)
        self.assertIn("failures span inputs; inspect main health", output)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.q.records(), [])
        self.assertEqual(before, {name: common.rev(f"refs/claims/{name}", str(self.repo)) for name in before})

    def test_S_07_7_interrupted_follower_resumes_without_resubmit(self):
        tips = [self.input(n) for n in ("a", "b")]
        with patch.object(ship, "sleep", side_effect=lambda _: signal.raise_signal(signal.SIGTERM)):
            code, output = self.run_ship("delivery", "a", "b")
        self.assertEqual(code, 75, output)
        self.assertEqual(self.q.get("delivery")["state"], "submitted")
        self.q.run_once()
        self.assertEqual(self.q.get("delivery")["state"], "landed")
        with patch.object(queue_client, "submit", side_effect=AssertionError("watcher resubmitted")):
            self.assert_ship("delivery", "--follow")
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.q.get("delivery")["inputs"], tips)
        self.assertEqual(self.q.get("delivery")["generation"], 0)
        for name in ("a", "b"):
            self.assertEqual(common.read_record(f"refs/claims/session/session-{name}", str(self.remote))["at"], self.clock)

    def test_auto_gather_cap_author_order_and_dependencies(self):
        self.input("c", after=["b"])
        self.input("b", after=["a"])
        self.input("a")
        self.input("d")
        self.input("foreign", machine="m-foreign")
        self.assert_ship("delivery", "--no-follow")
        self.assertEqual(self.q.get("delivery")["branches"], ["a", "b", "c"])

    def test_bundle_positions_explicit_cap_and_without(self):
        self.input("c", position=3, bundle="batch")
        self.input("b", position=2, bundle="batch")
        self.input("a", position=1, bundle="batch")
        self.input("d", position=4, bundle="batch")
        self.assert_ship("delivery", "--bundle", "batch", "--without", "c", "--no-follow")
        self.assertEqual(self.q.get("delivery")["branches"], ["a", "b", "d"])
        self.assert_ship("explicit", "d", "c", "b", "a", "--no-follow")
        self.assertEqual(len(self.q.get("explicit")["inputs"]), 4)

    def test_existing_name_and_missing_resubmit_refused_before_ready(self):
        self.input("a")
        self.input("b")
        self.assert_ship("delivery", "a", "b", "--no-follow")
        for args in (("delivery", "a", "b"), ("missing", "a", "b", "--resubmit")):
            code, output = self.run_ship(*args)
            self.assertEqual(code, 1, output)
        self.assertEqual(self.runs(), 1)

    def test_alone_globs_policy_kinds_and_recorded_override(self):
        self.config["aloneGlobs"] = {"migration": ["db/**"]}
        self.config["benchmarkGlobs"] = ["perf/*.json"]
        self.setup_checks("pass")
        self.input("a")
        self.input("db", {"db/schema.sql": "select 1;\n"})
        self.input("perf", {"perf/input.json": "{}\n"})
        self.input("policy", {"ci/check.py": "pass # replacement\n"})
        self.input("kind", {"work/open/change.md": "---\nkind: migration\n---\nChange\n"})
        for branch in ("db", "perf", "policy", "kind"):
            code, output = self.run_ship("reject-" + branch, "a", branch, "--no-follow")
            self.assertEqual(code, 1, output)
            self.assertIn(branch, output)
        self.assertEqual(self.runs(), 0)
        self.assert_ship("override", "a", "db", "--override", "compatible index update", "--no-follow")
        self.assertEqual(self.q.get("override")["overrides"], ["compatible index update"])
        self.assertEqual(common.read_record("refs/ship/requests/override", str(self.remote))["override"], "compatible index update")

    def test_single_reason_recorded_without_bypassing_alone_policy(self):
        self.input("a")
        self.assert_ship("solo", "a", "--only", "--reason", "urgent correction", "--no-follow")
        self.assertEqual(self.q.get("solo")["overrides"], [])
        self.assertEqual(common.read_record("refs/ship/requests/solo", str(self.remote))["onlyReason"], "urgent correction")

    def test_queue_guards_fail_before_ready(self):
        self.input("a")
        self.input("b")
        ctx = claims.Ctx(str(self.repo))
        record = common.make_record({"by": ctx.me}, self.base, str(self.repo))
        self.assertTrue(claims.push(ctx, [("refs/claims/queue-freeze", record, "")]))
        code, output = self.run_ship("delivery", "a", "b")
        self.assertEqual(code, 1, output)
        self.assertIn("freeze lock", output)
        self.assertEqual(self.runs(), 0)

    def test_drop_stacked_input_and_refuse_declared_survivor_dependency(self):
        self.setup_checks("import sys; sys.exit('src/b.py broke') if Path('src/b.py').exists() else None")
        self.input("a")
        b = self.input("b")
        self.input("c", start=b)
        output = self.assert_ship("delivery", "a", "b", "c", "--auto-drop", "--no-follow")
        self.assertIn("dropped b, c", output)
        self.assertEqual(self.q.get("delivery")["branches"], ["a"])
        self.assertIsNotNone(common.rev("refs/heads/c", str(self.remote)))
        ctx = claims.Ctx(str(self.repo))
        ctx.ship_name = "dependency"
        with self.assertRaisesRegex(common.GrowError, "survivor depends"):
            self.refuse_dependency(ctx, b)

    def refuse_dependency(self, ctx, b):
        sha, record = claims.read_claim(ctx, "a")
        record["after"] = ["b"]
        claims.write(ctx, "a", record, sha)
        return ship.reduced([("a", common.rev("a", str(self.repo))), ("b", b)], "FAIL bundle: src/b.py", self.base, ctx, [])

    def test_host_problem_never_drops_or_submits(self):
        self.setup_checks("import sys; sys.exit(2)")
        self.input("a")
        self.input("b")
        code, output = self.run_ship("delivery", "a", "b", "--auto-drop")
        self.assertEqual(code, 2, output)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.q.records(), [])

    def test_proof_tampering_refused(self):
        self.input("a")
        self.input("b")
        real = ship.prove
        def tamper(*args):
            code, proof, output = real(*args)
            proof["head"] = self.base
            return code, proof, output
        with patch.object(ship, "prove", side_effect=tamper):
            code, output = self.run_ship("delivery", "a", "b", "--no-follow")
        self.assertEqual(code, 1, output)
        self.assertIn("deterministic trial merge", output)
        self.assertEqual(self.q.records(), [])

    def test_input_moved_during_ready_refused(self):
        self.input("a")
        self.input("b")
        other = self.clone("other-machine")
        real = ship.prove
        def move(*args):
            result = real(*args)
            sh("git", "switch", "-q", "a", cwd=other)
            self.commit(other, {"race.txt": "moved\n"})
            sh("git", "push", "-q", "origin", "a", cwd=other)
            return result
        with patch.object(ship, "prove", side_effect=move):
            code, output = self.run_ship("delivery", "a", "b")
        self.assertEqual(code, 1, output)
        self.assertIn("moved or hand-off withdrawn", output)
        self.assertEqual(self.q.records(), [])

    def test_after_path_wait_merges_main_and_append_only_union(self):
        a = self.input("a", {"LOG.md": "Log\n- 2026-12-01 initial\n- 2026-12-02 a\n"})
        self.input("b")
        other = self.clone("other-machine")
        self.commit(other, {"dependency/ready.txt": "ready\n", "LOG.md": "Log\n- 2026-12-01 initial\n- 2026-12-03 main\n"})
        sh("git", "push", "-q", "origin", "main", cwd=other)
        self.assert_ship("delivery", "a", "b", "--after", "dependency/*.txt", "--no-follow")
        request = self.q.get("delivery")
        self.assertTrue(ship.ancestor(a, request["inputs"][0], str(self.repo)))
        self.assertIn("2026-12-02 a", sh("git", "show", f"{request['inputs'][0]}:LOG.md", cwd=self.repo))
        self.assertIn("2026-12-03 main", sh("git", "show", f"{request['inputs'][0]}:LOG.md", cwd=self.repo))
        self.assertIsNone(common.rev(f"refs/handoffs/{a}", str(self.remote)))
        self.assertTrue(trees.valid_handoff("a", request["inputs"][0], str(self.repo)))

    def test_after_unknown_request_and_timeout_without_sleeping(self):
        self.input("a")
        self.input("b")
        code, output = self.run_ship("unknown", "a", "b", "--after", "missing")
        self.assertEqual(code, 1, output)
        self.assertIn("unknown dependency request", output)
        code, output = self.run_ship("timeout", "a", "b", "--after", "missing/*.txt", "--after-timeout", "0.1")
        self.assertEqual(code, 75, output)
        self.assertEqual(self.ticks, 6)
        self.assertEqual(self.runs(), 0)

    def test_local_ci_culprit_repair_uses_fresh_request(self):
        ci = "from pathlib import Path\nimport sys\nif Path('src/b.py').exists():\n print('FAIL queue-check: src/b.py broke')\n sys.exit(1)\n"
        self.setup_checks("pass", ci)
        for name in ("a", "b", "c"):
            self.input(name)
        def worker(seconds):
            self.advance(seconds)
            self.q.run_once()
        with patch.object(ship, "sleep", side_effect=worker):
            self.assert_ship("delivery", "a", "b", "c", "--auto-drop")
        self.assertEqual(self.q.get("delivery")["state"], "failed")
        self.assertEqual(self.q.get("delivery-survivors")["state"], "landed")
        self.assertEqual(self.q.get("delivery-survivors")["branches"], ["a", "c"])
        self.assertEqual(self.runs(), 2)

    def test_hosted_submission_uses_adapter_and_no_client(self):
        self.config["queueMode"] = "hosted"
        self.setup_checks("pass")
        tips = [self.input(n) for n in ("a", "b")]
        with patch.object(ship, "hosted_status", return_value=None), patch.object(queue_hosted, "submit", return_value={"state": "queued", "url": "https://example.invalid/pr/1"}) as submit, patch.object(queue_client, "submit", side_effect=AssertionError("wrong transport")):
            self.assert_ship("delivery", "a", "b", "--no-follow")
        self.assertEqual(submit.call_args.args, ("delivery", tips, ["a", "b"]))

    def test_detached_cli_logs_and_records_worker(self):
        self.input("a")
        self.input("b")
        code, output = self.run_ship("delivery", "a", "b", "--no-follow", worker=False)
        log = common.state_dir(str(self.repo)) / "ship/delivery.log"
        self.assertEqual(code, 0, output + (log.read_text() if log.exists() else ""))
        self.assertIn("submitted delivery", log.read_text())
        control = queue.read_json(log.with_name("delivery.process.json"))
        self.assertIsInstance(control["pid"], int)
        self.assertNotEqual(control["pid"], os.getpid())
        self.assertFalse((log.parent / "delivery").exists())

    def test_cleanup_incomplete_returns_four(self):
        tips = [self.input(n) for n in ("a", "b")]
        self.assert_ship("delivery", "a", "b", "--no-follow")
        self.q.run_once()
        with patch.object(trees, "cleanup", return_value=4) as cleanup:
            code, output = self.run_ship("delivery", "--follow")
        self.assertEqual(code, 4, output)
        cleanup.assert_called_once()
        self.assertEqual(self.q.get("delivery")["inputs"], tips)

    def test_conflict_with_base_drops_only_attributed_input(self):
        self.setup_checks("pass", extra={"shared.txt": "base\n"})
        self.input("a")
        self.input("b", {"shared.txt": "branch\n"})
        self.input("c")
        other = self.clone("other-machine")
        self.commit(other, {"shared.txt": "main\n"})
        sh("git", "push", "-q", "origin", "main", cwd=other)
        self.assert_ship("delivery", "a", "b", "c", "--auto-drop", "--no-follow")
        self.assertEqual(self.q.get("delivery")["branches"], ["a", "c"])
        self.assertEqual(self.runs(), 1)  # the conflicted merge ran no checks

    def test_shared_conflict_and_alone_override_never_drop(self):
        self.setup_checks("pass", extra={"shared.txt": "base\n"})
        self.input("a", {"shared.txt": "a\n"})
        self.input("b", {"shared.txt": "b\n"})
        code, output = self.run_ship("conflicted", "a", "b", "--auto-drop", "--no-follow")
        self.assertEqual(code, 1, output)
        self.assertIn("failures span inputs; inspect main health", output)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.q.records(), [])
        self.input("migration", {"migrations/001-new.sql": "select 1;\n"})
        ctx = claims.Ctx(str(self.repo))
        ctx.ship_name = "alone"
        with self.assertRaisesRegex(common.GrowError, "containing an alone input"):
            ship.reduced([("a", common.rev("a", str(self.repo))), ("migration", common.rev("migration", str(self.repo)))],
                         "FAIL bundle: shared.txt", self.base, ctx, ["migration"])

    def test_author_order_and_standalone_tip_proof(self):
        with patch.dict(os.environ, GIT_AUTHOR_DATE="@1700000200 +0000", GIT_COMMITTER_DATE="@1700000200 +0000"):
            self.input("a")
        with patch.dict(os.environ, GIT_AUTHOR_DATE="@1700000100 +0000", GIT_COMMITTER_DATE="@1700000100 +0000"):
            tip = self.input("z")
        # Replace z's hand-off with a real ready proof at its tip.
        self.assertEqual(ready.main(["--base", self.base, "--bundle", "z"]), 0)
        old = common.rev(f"refs/handoffs/{tip}", str(self.repo))
        self.assertTrue(claims.push(claims.Ctx(str(self.repo)), [(f"refs/handoffs/{tip}", None, old)]))
        self.assert_ship("delivery", "--no-follow")
        self.assertEqual(self.q.get("delivery")["branches"], ["z", "a"])

    def test_repeated_check_on_unrelated_inputs_stops_main_health(self):
        self.setup_checks("import sys; sys.exit('src/b.py broke')")
        self.input("a")
        self.input("b")
        self.input("c")
        self.input("d")
        self.assertEqual(self.run_ship("first", "a", "b")[0], 1)
        code, output = self.run_ship("second", "c", "d", "--auto-drop")
        self.assertEqual(code, 1, output)
        self.assertIn("same check failed on unrelated requests", output)
        self.assertEqual(self.q.records(), [])

    def test_relative_queue_repo_survives_detached_checkout(self):
        self.config["queueRepo"] = "../remote.git"
        self.setup_checks("pass")
        self.input("a")
        self.input("b")
        self.assert_ship("delivery", "a", "b", "--no-follow")
        self.assertEqual(self.q.get("delivery")["state"], "submitted")

    def test_managed_squash_landing_cleans_up(self):
        self.input("a")
        self.input("b")
        tree = pathlib.Path(trees.config_for(str(self.repo))["treesRoot"]) / "agent-a"
        tree.parent.mkdir(parents=True, exist_ok=True)
        sh("git", "worktree", "add", "-q", "--detach", str(tree), "a", cwd=self.repo)
        trees.write_json(trees.agent_path("agent-a", str(self.repo)), {
            "name": "agent-a", "branch": "a", "tree": str(tree), "items": ["a"],
            "pid": None, "by": common.machine_id(), "session": "session-a", "startedAt": self.clock})
        self.assert_ship("delivery", "a", "b", "--no-follow")
        self.q.run_once()
        code, output = self.run_ship("delivery", "--follow")
        self.assertEqual(code, 0, output)  # squash landing is recognised through refs/queue/landed/<tip>
        self.assertFalse(tree.exists(), output)

    def test_landing_releases_claims_and_deletes_landed_branches(self):
        self.input("a")
        self.input("b")
        self.assert_ship("delivery", "a", "b", "--no-follow")
        self.q.run_once()
        code, output = self.run_ship("delivery", "--follow")
        self.assertEqual(code, 0, output)
        for branch in ("a", "b"):
            self.assertIsNone(common.rev(f"refs/claims/{branch}", str(self.remote)), output)
            self.assertIsNone(common.rev(f"refs/heads/{branch}", str(self.remote)), output)
        self.assertEqual(sh("git", "for-each-ref", "refs/handoffs/", cwd=self.remote).strip(), "")

    def test_stop_uses_identity_checked_harness(self):
        folder = common.state_dir(str(self.repo)) / "ship"
        queue.write_json(folder / "delivery.process.json", {"pid": 123456, "identity": "recorded start"})
        with patch.object(ship.harness, "stop") as stop:
            code, output = self.run_ship("--stop", "delivery", worker=False)
        self.assertEqual(code, 75, output)
        stop.assert_called_once_with(123456, "recorded start")

    def test_no_proof_and_unauthenticated_handoff_refuse(self):
        tip = self.input("a")
        self.input("b")
        ref = f"refs/handoffs/{tip}"
        old = common.rev(ref, str(self.repo))
        bad = common.make_record({"kind": "handoff", "branch": "a", "head": tip, "friction": ""}, tip, str(self.repo))
        self.assertTrue(claims.push(claims.Ctx(str(self.repo)), [(ref, bad, old)]))
        code, output = self.run_ship("delivery", "a", "b")
        self.assertEqual(code, 1, output)
        self.assertIn("valid hand-off or proof", output)
        self.assertEqual(self.runs(), 0)

    def test_owner_resubmit_uses_stopped_request(self):
        tips = [self.input(n) for n in ("a", "b")]
        self.assert_ship("delivery", "a", "b", "--no-follow")
        self.q.transition(self.q.get("delivery"), "failed", "stopped fixture")
        self.assert_ship("delivery", "a", "b", "--resubmit", "--no-follow")
        request = self.q.get("delivery")
        self.assertEqual(request["generation"], 1)
        self.assertEqual(request["inputs"], tips)
        self.assertEqual(len(request["attempts"]), 1)

    def test_glob_environment_overrides_use_shared_list_convention(self):
        with patch.dict(os.environ, GROW_MIGRATIONS_DIR="db", GROW_MIGRATION_GLOBS="schema/**,db/*.sql",
                        GROW_BENCHMARK_GLOBS="perf/**,timing/*.json", GROW_ALONE_GLOBS='{"migration":["ddl/**"]}'):
            config = ship.settings(str(self.repo))
        self.assertEqual(config["migrationGlobs"], ["schema/**", "db/*.sql"])
        self.assertEqual(config["benchmarkGlobs"], ["perf/**", "timing/*.json"])
        self.assertEqual(config["aloneGlobs"], {"migration": ["ddl/**"]})

    def test_after_request_defers_external_dependency_until_landing(self):
        self.input("a")
        self.input("b")
        self.input("c", after=["a"])
        self.input("d")
        self.assert_ship("first", "a", "b", "--no-follow")
        def land(seconds):
            self.advance(seconds)
            self.q.run_once()
        with patch.object(ship, "sleep", side_effect=land):
            self.assert_ship("second", "c", "d", "--after", "first", "--no-follow")
        self.assertEqual(self.q.get("first")["state"], "landed")
        self.assertEqual(self.q.get("second")["branches"], ["c", "d"])
        job = queue.read_json(common.state_dir(str(self.repo)) / "ship/second.json")
        self.assertEqual(job["proof"]["base"], self.q.get("first")["candidate"])

    def test_new_installed_module_ships_alone(self):
        sh("git", "rm", "-q", ".grow/policy-files.json", cwd=self.repo)
        self.commit(self.repo, {"kit/grow/existing.py": "pass\n"}, "use derived installer files")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.base = common.rev("main", str(self.repo))
        self.input("a")
        self.input("newpolicy", {"kit/grow/new.py": "pass\n"})
        code, output = self.run_ship("delivery", "a", "newpolicy", "--no-follow")
        self.assertEqual(code, 1, output)
        self.assertIn("must ship alone: newpolicy", output)
        self.assertEqual(self.runs(), 0)

    def test_shared_failure_inputs_are_data_not_git_options(self):
        tip = self.input("a")
        ctx = claims.Ctx(str(self.repo))
        record = {"base": self.base, "checks": ["bundle"], "inputs": ["--output=unexpected-file"]}
        sha = common.make_record(record, self.base, str(self.repo))
        self.assertTrue(claims.push(ctx, [("refs/ship/failures/forged", sha, "")]))
        with self.assertRaisesRegex(common.GrowError, "invalid shared ship failure inputs"):
            ship.note_failure("delivery", [("a", tip)], "FAIL bundle: src/a.py", self.base, ctx)
        self.assertFalse((self.repo / "unexpected-file").exists())


if __name__ == "__main__":
    unittest.main()
