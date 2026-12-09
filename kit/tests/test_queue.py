"""Spec 08 scenarios and queue failure boundaries. Clocks are injected, never slept."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
from unittest import mock

from helpers import RepoTest, sh
from grow import queue, queue_client, queue_hosted
from grow.common import GrowError, make_record, read_record, rev


class QueueTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.clock = 1_800_000_000
        self.nano = self.clock * 1_000_000_000
        self.ticks = 0.0
        self.config = {"queueCiCommand": [sys.executable, "kit/ci.py"], "appendOnly": ["LOG.md"],
                       "policyRetrySeconds": 10}
        self.commit(self.repo, {".grow/config.json": json.dumps(self.config),
                                ".grow/policy-files.json": json.dumps(["kit/ci.py"]),
                                "kit/ci.py": "import pathlib, sys\np = pathlib.Path('bad.txt')\nsys.exit(int(p.exists() and p.read_text() == 'fail'))\n",
                                "LOG.md": "Log\n- 2026-12-01 initial\n"})
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.base = rev("main", str(self.repo))
        for attribute, value in (("now", lambda: self.clock), ("time_ns", lambda: self.nano),
                                 ("monotonic", lambda: self.ticks), ("sleep", self.advance)):
            patcher = mock.patch.object(queue, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.q = queue.Queue(self.remote)

    def advance(self, seconds):
        self.ticks += seconds
        self.clock += int(seconds)
        self.nano += int(seconds * 1_000_000_000)

    def input(self, name, files, base=None, repo=None):
        repo = repo or self.repo
        sh("git", "switch", "-q", "-C", name, base or self.base, cwd=repo)
        sha = self.commit(repo, files)
        sh("git", "push", "-q", "origin", name, cwd=repo)
        return sha

    def upload(self, name, inputs):
        for i, sha in enumerate(inputs, 1):
            sh("git", "push", "-q", "--force", "origin", f"{sha}:refs/queue/inputs/{name}/{i}", cwd=self.repo)

    def submit(self, name, inputs, branches=None, resubmit=False):
        self.upload(name, inputs)
        return self.q.submit(name, inputs, branches, resubmit=resubmit)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = queue.main([*argv, "--repo", str(self.remote)])
        return code, out.getvalue(), err.getvalue()

    def test_S_08_1_exact_candidate_lands(self):
        a = self.input("a", {"a.txt": "a\n", "notes/2026-12-02-bundle.md": "# Combined delivery\n"})
        b = self.input("b", {"b.txt": "b\n"})
        self.submit("bundle", [a, b], ["a", "b"])
        self.assertEqual(self.run_cli("run-once")[0], 0)
        request = self.q.get("bundle")
        candidate = request["candidate"]
        self.assertEqual(request["state"], "landed")
        self.assertEqual(self.q.main_sha(), candidate)
        self.assertEqual(sh("git", "rev-list", "--parents", "-n1", candidate, cwd=self.remote).split(), [candidate, self.base])
        self.assertTrue(self.q.passed(candidate))
        self.assertTrue(self.q.passed(self.base))
        message = sh("git", "log", "-1", "--format=%B", candidate, cwd=self.remote)
        self.assertIn("bundle: Combined delivery", message)
        for sha, branch in ((a, "a"), (b, "b")):
            self.assertIn(f"Input-Commit: {sha}", message)
            self.assertIn(f"Input-Branch: {branch}", message)
            self.assertEqual(rev(f"refs/queue/landed/{sha}", str(self.remote)), candidate)
        self.assertFalse(self.q.refs("refs/queue/requests/bundle/"))
        self.assertEqual(len(self.q.refs("refs/archive/bundle/")), 2)
        self.assertEqual(self.q.show(candidate, "a.txt"), "a\n")
        self.assertEqual(self.q.show(candidate, "b.txt"), "b\n")

    def test_S_08_2_main_moved_rebuilds_and_retests(self):
        a = self.input("a", {"a.txt": "a"})
        moved = self.input("moved", {"moved.txt": "m"})
        self.submit("request", [a])
        tested = []
        original = self.q.run_ci
        def ci(sha, name=None, slot=0):
            result = original(sha, name, slot)
            if name:
                tested.append(sha)
                if len(tested) == 1:
                    sh("git", "update-ref", "refs/heads/main", moved, self.base, cwd=self.remote)
            return result
        with mock.patch.object(self.q, "run_ci", ci):
            self.q.run_once()
        request = self.q.get("request")
        self.assertEqual(request["state"], "landed")
        self.assertEqual(request["base"], moved)
        self.assertEqual(len(tested), 2)
        self.assertNotEqual(*tested)
        self.assertEqual(self.q.main_sha(), tested[1])

    def test_S_08_3_deterministic_squash(self):
        a = self.input("a", {"a.txt": "a"})
        b = self.input("b", {"b.txt": "b"})
        request = self.submit("deterministic", [a, b], ["a", "b"])
        first = self.q.build_candidate(request, self.base)
        self.advance(999)
        second = self.q.build_candidate(request, self.base)
        self.assertEqual(first, second)
        stamp = sh("git", "show", "-s", "--format=%at %ct %ae %ce", first[0], cwd=self.remote).split()
        self.assertEqual(stamp, [str(request["order"] // 1_000_000_000)] * 2 + ["queue@example.invalid"] * 2)

    def test_S_08_4_failure_reconciles_stack(self):
        a = self.input("a", {"bad.txt": "fail"})
        b = self.input("b", {"b.txt": "b"})
        self.submit("first", [a])
        self.advance(1)
        self.submit("second", [b])
        original = self.q.run_ci
        speculative = []
        def ci(sha, name=None, slot=0):
            if name == "first":
                speculative.append(self.q.get("second")["candidate"])
                self.assertEqual(self.q.get("second")["base"], sha)
            return original(sha, name, slot)
        with mock.patch.object(self.q, "run_ci", ci):
            self.q.run_once()
        first, second = self.q.get("first"), self.q.get("second")
        self.assertEqual(first["state"], "failed")
        self.assertEqual(second["state"], "landed")
        self.assertEqual(second["base"], self.base)
        self.assertNotEqual(second["candidate"], speculative[0])
        self.assertIsNone(self.q.show(self.q.main_sha(), "bad.txt"))

    def test_S_08_5_cancel_loses_promotion_race(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("race", [a])
        with queue.lock(self.q.state / "admission.lock"):
            request = self.q.prepare()[0]
        self.q.run_ci(self.base)
        self.q.run_ci(request["candidate"])
        request["ciExitCode"] = 0
        self.q.transition(request, "promoting")
        self.assertEqual(self.q.cancel("race")["state"], "promoting")
        self.assertTrue(self.q.promote(self.q.get("race")))
        result = self.q.get("race")
        self.assertEqual(result["state"], "landed")
        self.assertTrue(result["cancelTooLate"])
        self.assertEqual(self.q.main_sha(), result["candidate"])

    def test_S_08_6_resubmit_keeps_place(self):
        a = self.input("a", {"bad.txt": "fail"})
        original = self.submit("repair", [a])
        self.q.run_once()
        self.advance(300)
        b = self.input("b", {"b.txt": "b"})
        self.submit("later-one", [b])
        self.advance(300)
        c = self.input("c", {"c.txt": "c"})
        self.submit("later-two", [c])
        self.advance(600)
        fixed = self.input("a-fixed", {"bad.txt": "fixed"}, base=a)
        repaired = self.submit("repair", [fixed], ["a-fixed"], resubmit=True)
        self.assertEqual(repaired["order"], original["order"])
        self.assertEqual([r["name"] for r in self.q.records(True)], ["repair", "later-one", "later-two"])
        self.assertEqual(rev("refs/queue/requests/repair/1", str(self.remote)), fixed)
        self.assertFalse(list((self.q.state / "intents").glob("*.json")))
        self.q.run_once()
        self.assertEqual([r["state"] for r in self.q.records()], ["landed"] * 3)

    def test_S_08_7_append_only_lines_union(self):
        initial = self.q.show(self.base, "LOG.md")
        a = self.input("a", {"LOG.md": initial + "- 2026-12-02 alpha\n"})
        b = self.input("b", {"LOG.md": initial + "- 2026-12-03 beta\n"})
        self.submit("first", [a])
        self.advance(1)
        self.submit("second", [b])
        self.q.run_once()
        self.assertEqual([r["state"] for r in self.q.records()], ["landed", "landed"])
        text = self.q.show(self.q.main_sha(), "LOG.md")
        self.assertEqual(text, initial + "- 2026-12-02 alpha\n- 2026-12-03 beta\n")

    def test_S_08_8_policy_hold_after_three_failed_canaries(self):
        old_runner = self.q.show(self.base, "kit/ci.py")
        a = self.input("policy", {"kit/ci.py": old_runner + "# new installed runner\n"})
        self.submit("policy", [a])
        with mock.patch.object(self.q, "run_canary", return_value=False) as canary:
            self.q.run_once()
            self.assertEqual(self.q.get("policy")["state"], "landed")
            self.assertTrue((self.q.state / "policy-pending").exists())
            for _ in range(2):
                self.advance(10)
                self.q.run_once()
            self.assertEqual(canary.call_count, 3)
        self.assertTrue((self.q.state / "policy.hold").exists())
        self.assertEqual((self.q.state / "policy/kit/ci.py").read_text(), old_runner)
        b = self.input("b", {"b.txt": "b"})
        self.upload("held", [b])
        code, _out, error = self.run_cli("submit", "held", b)
        self.assertEqual(code, 1)
        self.assertIn("policy.hold", error)

    def test_guards_validation_and_foreign_claims(self):
        a = self.input("a", {"a.txt": "a"})
        self.upload("valid", [a])
        with self.assertRaisesRegex(GrowError, "distinct full"):
            self.q.submit("valid", [a, a])
        with self.assertRaisesRegex(GrowError, "uploaded"):
            self.q.submit("missing", [a])
        marker = self.input("marker", {"conflict.txt": "<<<<<<< ours\n=======\n>>>>>>> theirs\n"})
        self.upload("marker", [marker])
        with self.assertRaisesRegex(GrowError, "conflict markers"):
            self.q.submit("marker", [marker])
        freeze = make_record({"by": "m-other"}, self.base, str(self.repo))
        sh("git", "push", "-q", "origin", f"{freeze}:refs/claims/queue-freeze", cwd=self.repo)
        with self.assertRaisesRegex(GrowError, "freeze"):
            self.q.submit("valid", [a])
        sh("git", "update-ref", "-d", "refs/claims/queue-freeze", cwd=self.remote)
        foreign = make_record({"by": "m-other", "branch": "a", "paths": ["a.txt"]}, self.base, str(self.repo))
        sh("git", "push", "-q", "origin", f"{foreign}:refs/claims/item", cwd=self.repo)
        with self.assertRaisesRegex(GrowError, "foreign-claimed"):
            self.q.submit("valid", [a])
        foreign = make_record({"by": "m-other", "branch": "a", "paths": []}, self.base, str(self.repo))
        sh("git", "push", "-q", "--force", "origin", f"{foreign}:refs/claims/item", cwd=self.repo)
        with self.assertRaisesRegex(GrowError, "foreign unlanded"):
            self.q.submit("valid", [a])

    def test_duplicate_series_and_unrelated_root_refused(self):
        a = self.input("a", {"migrations/001-a.sql": "a"})
        b = self.input("b", {"migrations/001-b.sql": "b"})
        self.upload("duplicate", [a, b])
        with self.assertRaisesRegex(GrowError, "duplicate numbered"):
            self.q.submit("duplicate", [a, b])
        other = self.clone("other-machine")
        sh("git", "switch", "--orphan", "unrelated", cwd=other)
        unrelated = self.commit(other, {"unrelated.txt": "x"})
        sh("git", "push", "-q", "origin", f"{unrelated}:refs/queue/inputs/unrelated/1", cwd=other)
        with self.assertRaisesRegex(GrowError, "history root"):
            self.q.submit("unrelated", [unrelated])

    def test_pins_and_policy_are_promotion_preconditions(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("pins", [a])
        request = self.q.prepare()[0]
        self.q.run_ci(self.base)
        self.q.run_ci(request["candidate"])
        request["ciExitCode"] = 0
        self.q.save(request)
        sh("git", "update-ref", "refs/queue/requests/pins/1", self.base, a, cwd=self.remote)
        self.assertFalse(self.q.promote(request))
        self.assertEqual(self.q.get("pins")["state"], "superseded")
        self.assertEqual(self.q.main_sha(), self.base)
        self.submit("policy-bind", [a])
        self.q.prepare()
        (self.q.state / "policy/kit/ci.py").write_text("# changed installed policy\n")
        self.q.prepare()
        self.assertEqual(self.q.get("policy-bind")["state"], "superseded")

    def test_resubmit_intent_recovers_after_ref_transaction(self):
        a = self.input("a", {"bad.txt": "fail"})
        self.submit("repair", [a])
        self.q.run_once()
        fixed = self.input("fixed", {"bad.txt": "fixed"}, a)
        self.upload("repair", [fixed])
        real_save = self.q.save
        def crash(record):
            if record["state"] == "submitted":
                raise RuntimeError("simulated crash")
            real_save(record)
        with mock.patch.object(self.q, "save", crash), self.assertRaisesRegex(RuntimeError, "simulated crash"):
            self.q.submit("repair", [fixed], ["fixed"], resubmit=True)
        self.assertEqual(rev("refs/queue/requests/repair/1", str(self.remote)), fixed)
        self.assertEqual(self.q.get("repair")["state"], "failed")
        self.q.run_once()
        self.assertEqual(self.q.get("repair")["state"], "landed")
        self.assertFalse(list((self.q.state / "intents").glob("*.json")))

    def test_resubmit_expiry_and_rewritten_input_refused(self):
        a = self.input("a", {"bad.txt": "fail"})
        first = self.submit("repair", [a])
        self.q.run_once()
        b = self.input("b", {"b.txt": "b"})
        self.upload("repair", [b])
        with self.assertRaisesRegex(GrowError, "descend"):
            self.q.submit("repair", [b], resubmit=True)
        self.advance(3601)
        fixed = self.input("fixed", {"bad.txt": "fixed"}, a)
        repaired = self.submit("repair", [fixed], resubmit=True)
        self.assertGreater(repaired["order"], first["order"])

    def test_cancel_pending_foreign_owner_and_wait_exit_codes(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("cancel", [a])
        self.assertEqual(self.run_cli("status", "cancel", "--wait", "--timeout", "3")[0], 75)
        with mock.patch.dict(os.environ, {"GROW_MACHINE": "m-other"}):
            self.assertEqual(self.run_cli("cancel", "cancel")[0], 1)
        with queue.lock(self.q.state / "worker.lock"):
            self.assertEqual(self.q.cancel("cancel")["message"], "cancel pending")
            self.assertEqual(self.q.run_once(), {"state": "busy"})
        self.assertEqual(self.run_cli("status", "cancel", "--wait")[0], 1)
        self.submit("land", [a])
        self.q.run_once()
        self.assertEqual(self.run_cli("status", "land", "--wait")[0], 0)
        with mock.patch.object(queue, "sleep", side_effect=KeyboardInterrupt):
            self.submit("wait", [self.input("b", {"b.txt": "b"})])
            self.assertEqual(self.run_cli("status", "wait", "--wait")[0], 75)

    def test_cancel_signals_running_process_group(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("running", [a])
        request = self.q.prepare()[0]
        script = "import sys\nprint('ready', flush=True)\nsys.stdin.read()\n"
        proc = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        queue.write_json(self.q.status_path(request["candidate"]), {"state": "running", "pgid": proc.pid})
        self.q.transition(request, "testing")
        self.q.cancel("running")
        proc.communicate(timeout=10)
        self.assertLess(proc.returncode, 0)
        self.assertEqual(self.q.get("running")["state"], "superseded")

    def test_duplicate_evidence_and_interrupted_run(self):
        self.submit("initialize", [self.input("a", {"a.txt": "a"})])
        result = self.q.run_ci(self.base)
        self.assertEqual(result, self.q.run_ci(self.base))
        queue.write_json(self.q.status_path(self.base), {**result, "state": "running", "pgid": None})
        interrupted = self.q.run_ci(self.base)
        self.assertEqual(interrupted["state"], "failed")
        self.assertEqual(interrupted["exitCode"], 75)
        self.assertEqual(interrupted, self.q.run_ci(self.base))

    def test_retire_and_takeover_with_second_machine(self):
        a = self.input("a", {"bad.txt": "fail"})
        self.submit("stopped", [a], ["a"])
        self.q.run_once()
        other = self.clone("other-machine")
        self.assertTrue(other.is_dir())
        with mock.patch.dict(os.environ, {"GROW_MACHINE": "m-other", "GROW_SESSION": "s-other"}):
            q = queue.Queue(self.remote)
            with self.assertRaisesRegex(GrowError, "quiet"):
                q.takeover("stopped")
            with self.assertRaisesRegex(GrowError, "foreign retire"):
                q.retire("stopped", "old")
            self.advance(3601)
            taken = q.takeover("stopped")
            self.assertEqual(taken["owner"], "m-other")
            self.assertEqual(rev("refs/heads/takeover/stopped/1", str(self.remote)), a)
            claim = read_record("refs/claims/queue/stopped", str(self.remote))
            self.assertEqual(claim["by"], "m-other")
            self.assertEqual(q.retire("stopped", "repaired elsewhere")["state"], "retired")

    def test_policy_success_uses_installed_runner_then_installs_exact_landing(self):
        original = self.q.show(self.base, "kit/ci.py")
        changed = original + "# version two\n"
        a = self.input("policy", {"kit/ci.py": changed})
        self.submit("policy", [a])
        self.q.run_once()
        self.assertEqual(self.q.get("policy")["state"], "landed")
        self.assertEqual((self.q.state / "policy/kit/ci.py").read_text(), changed)
        self.assertFalse((self.q.state / "policy-pending").exists())
        self.assertFalse((self.q.state / "policy.hold").exists())

    def test_local_client_and_ssh_argument_transport(self):
        a = self.input("a", {"a.txt": "a"})
        config = {**self.config, "remote": "origin", "networkSeconds": 10,
                  "queueHost": "local", "queueRepo": str(self.remote), "repoSalt": "test"}
        with mock.patch.object(queue_client, "load_config", return_value=config):
            result = queue_client.submit("client", [a], ["a"], cwd=str(self.repo))
        self.assertEqual(result["owner"], self.q.me)
        self.assertEqual(rev("refs/queue/inputs/client/1", str(self.remote)), a)
        config["queueHost"] = "queue.example.invalid"
        config["queueRepo"] = "/srv/queue repo.git"
        real_run = subprocess.run
        calls = []
        def run(argv, **kwargs):
            if argv[0] == "ssh":
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "submitted"}), "")
            return real_run(argv, **kwargs)
        with mock.patch.object(queue_client, "load_config", return_value=config), mock.patch.object(subprocess, "run", run):
            queue_client.submit("ssh-client", [a], ["a"], cwd=str(self.repo))
        self.assertEqual(calls[0][:3], ["ssh", "--", "queue.example.invalid"])
        self.assertIn("'/srv/queue repo.git'", calls[0])

    def test_hosted_bundle_one_pr_fake_gh(self):
        a = self.input("a", {"a.txt": "a"})
        b = self.input("b", {"b.txt": "b"})
        bindir = self.tmp / "bin"
        bindir.mkdir()
        log = self.tmp / "gh.jsonl"
        fake = bindir / "gh"
        fake.write_text("#!" + sys.executable + "\n" +
                        "import json, os, pathlib, sys\n"
                        "args = sys.argv[1:]\n"
                        "entry = {'args': args}\n"
                        "if '--body-file' in args: entry['body'] = pathlib.Path(args[args.index('--body-file') + 1]).read_text()\n"
                        "with open(os.environ['FAKE_GH_LOG'], 'a') as out: out.write(json.dumps(entry) + '\\n')\n"
                        "if args[:2] == ['pr', 'list']: print('[]')\n"
                        "elif args[:2] == ['pr', 'create']: print('https://example.invalid/pull/1')\n")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ["PATH"], "FAKE_GH_LOG": str(log)}):
            result = queue_hosted.submit("hosted", [a, b], ["a", "b"], cwd=str(self.repo))
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([entry["args"][:2] for entry in entries], [["pr", "list"], ["pr", "create"], ["pr", "merge"]])
        self.assertIn(a, entries[1]["body"])
        self.assertIn(b, entries[1]["body"])
        self.assertLess(entries[1]["body"].index(a), entries[1]["body"].index(b))
        self.assertIn("--auto", entries[2]["args"])
        tip = rev("refs/heads/bundle/hosted", str(self.remote))
        self.assertEqual(tip, result["candidate"])
        self.assertTrue(self.q.ancestor(a, tip))
        self.assertTrue(self.q.ancestor(b, tip))

    def test_runner_slots_parallelize_without_exceeding_depth(self):
        self.q.config.update(speculativeDepth=2, runnerSlots=2)
        for name in ("a", "b", "c"):
            self.submit(name, [self.input(name, {name + ".txt": name})])
            self.advance(1)
        self.q.run_ci(self.base)
        barrier = threading.Barrier(2)
        original = self.q.run_ci
        first_wave = set()
        mutex = threading.Lock()
        def ci(sha, name=None, slot=0):
            if name in ("a", "b"):
                with mutex:
                    initial = name not in first_wave
                    first_wave.add(name)
                if initial:
                    self.assertIsNone(self.q.get("c")["candidate"])
                    barrier.wait(timeout=15)
            return original(sha, name, slot)
        with mock.patch.object(self.q, "run_ci", ci):
            self.q.run_once()
        self.assertEqual(first_wave, {"a", "b"})
        self.assertEqual([r["state"] for r in self.q.records()], ["landed"] * 3)

    def test_conflict_on_main_does_not_delay_successor(self):
        a = self.input("a", {"README.md": "first\n"})
        b = self.input("b", {"b.txt": "b"})
        moved = self.input("moved", {"README.md": "different\n"})
        self.submit("conflict", [a])
        self.advance(1)
        self.submit("successor", [b])
        sh("git", "update-ref", "refs/heads/main", moved, self.base, cwd=self.remote)
        self.q.run_once()
        self.assertEqual(self.q.get("conflict")["state"], "conflict")
        self.assertEqual(self.q.get("successor")["state"], "landed")

    def test_main_without_passed_ci_blocks_candidate_testing(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("blocked", [a])
        self.q.ci_command = [sys.executable, "-c", "raise SystemExit(1)"]
        self.q.run_once()
        request = self.q.get("blocked")
        self.assertEqual(request["state"], "blocked")
        self.assertIsNone(self.q.evidence(request["candidate"]))
        self.assertEqual(self.q.main_sha(), self.base)

    def test_promoting_recovers_before_and_after_main_cas(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("recover", [a])
        request = self.q.prepare()[0]
        self.q.run_ci(self.base)
        self.q.run_ci(request["candidate"])
        request["ciExitCode"] = 0
        self.q.transition(request, "promoting")
        self.q.cancel("recover")
        self.q.run_once()
        self.assertTrue(self.q.get("recover")["cancelTooLate"])
        self.assertEqual(self.q.get("recover")["state"], "landed")
        # Simulate the other crash boundary: main moved, finalization did not run.
        b = self.input("b", {"b.txt": "b"})
        self.submit("after-cas", [b])
        request = self.q.prepare()[0]
        self.q.run_ci(request["candidate"])
        request["ciExitCode"] = 0
        self.q.transition(request, "promoting")
        sh("git", "update-ref", "refs/heads/main", request["candidate"], request["base"], cwd=self.remote)
        self.q.run_once()
        self.assertEqual(self.q.get("after-cas")["state"], "landed")
        self.assertTrue(rev("refs/archive/after-cas/1", str(self.remote)))

    def test_explicit_resubmit_retries_same_candidate_without_erasing_evidence(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("retry", [a])
        self.q.run_ci(self.base)
        self.q.ci_command = [sys.executable, "-c", "raise SystemExit(1)"]
        self.q.run_once()
        first = self.q.get("retry")
        self.assertEqual(first["state"], "failed")
        self.q.ci_command = None
        self.submit("retry", [a], resubmit=True)
        self.q.run_once()
        last = self.q.get("retry")
        self.assertEqual(first["candidate"], last["candidate"])
        self.assertEqual(last["state"], "landed")
        evidence = self.q.evidence(last["candidate"])
        self.assertEqual(evidence["history"][-1]["exitCode"], 1)
        self.assertEqual(evidence["exitCode"], 0)

    def test_worker_signal_fails_evidence_and_stops_ci(self):
        a = self.input("a", {"a.txt": "a"})
        self.submit("interrupt", [a])
        fifo = self.tmp / "ci-started"
        os.mkfifo(fifo)
        script = ("import pathlib, sys\n"
                  "if pathlib.Path('a.txt').exists():\n"
                  f" with open({str(fifo)!r}, 'w') as out: out.write('ready\\n')\n"
                  " sys.stdin.read()\n")
        proc = subprocess.Popen([sys.executable, "-B", "-m", "grow.queue", "run-once", "--repo", str(self.remote),
                                 "--ci-command", sys.executable, "-c", script], cwd=pathlib.Path(queue.__file__).parents[1],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        with fifo.open() as started:
            self.assertEqual(started.readline().strip(), "ready")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 75, (out, err))
        request = self.q.get("interrupt")
        self.assertEqual(request["state"], "failed")
        self.assertEqual(self.q.evidence(request["candidate"])["exitCode"], 75)

    def test_policy_copy_is_exact_and_installed_package_runs_canary(self):
        # Include the queue package itself: the canary must import and run that copy.
        source = pathlib.Path(queue.__file__).parent
        files = {f"kit/grow/{name}": (source / name).read_text() for name in ("queue.py", "common.py", "__init__.py")}
        files[".grow/policy-files.json"] = json.dumps(["kit/ci.py", *files])
        a = self.input("policy-package", files)
        self.submit("install-package", [a])
        self.q.run_once()
        self.assertEqual(self.q.get("install-package")["state"], "landed")
        self.assertFalse((self.q.state / "policy-pending").exists())
        runner = self.q.state / "policy/kit/grow/queue.py"
        self.assertEqual(runner.read_bytes(), (source / "queue.py").read_bytes())
        code = "import grow.queue; print(grow.queue.main(['status', '--repo', " + repr(str(self.remote)) + ", 'install-package']))"
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=source.parent, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.splitlines()[0])["state"], "landed")
        # A worker already loaded from policy must still import the next version freshly.
        sh("git", "fetch", "-q", "origin", "main", cwd=self.repo)
        broken = self.input("broken-policy", {"kit/grow/queue.py": "invalid syntax !\n"}, base=self.q.main_sha())
        self.submit("broken-policy", [broken])
        run = subprocess.run([sys.executable, "-B", "-m", "grow.queue", "run-once", "--repo", str(self.remote)],
                             cwd=source.parent, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.q.get("broken-policy")["state"], "landed")
        self.assertEqual(queue.read_json(self.q.state / "policy-pending")["failures"], 1)
        self.assertEqual(runner.read_bytes(), (source / "queue.py").read_bytes())
        # Policy data preserves bytes and executable modes, including CRLF source.
        raw = b"print('ok')\r\n"
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.remote, input=raw, capture_output=True, check=True).stdout.decode().strip()
        index = self.tmp / "policy.index"
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(index)}):
            sh("git", "read-tree", self.q.main_sha(), cwd=self.remote)
            sh("git", "update-index", "--cacheinfo", f"100755,{blob},kit/ci.py", cwd=self.remote)
            tree = sh("git", "write-tree", cwd=self.remote)
        candidate = self.q.commit_tree(tree, self.q.main_sha(), "byte copy\n", self.nano)
        snapshot = self.q.policy_snapshot(candidate)
        self.q.install(snapshot)
        self.assertEqual((self.q.state / "policy/kit/ci.py").read_bytes(), raw)
        self.assertEqual((self.q.state / "policy/kit/ci.py").stat().st_mode & 0o777, 0o755)

    def test_takeover_authorizes_previous_machine_handoff_history(self):
        a = self.input("a", {"bad.txt": "fail"})
        handoff = make_record({"head": a, "branch": "a", "by": self.q.me}, a, str(self.repo))
        sh("git", "push", "-q", "origin", f"{handoff}:refs/handoffs/{a}", cwd=self.repo)
        self.submit("take", [a], ["a"])
        self.q.run_once()
        other = self.clone("repair-machine")
        self.advance(3601)
        with mock.patch.dict(os.environ, {"GROW_MACHINE": "m-other", "GROW_SESSION": "s-other"}):
            q = queue.Queue(self.remote)
            q.takeover("take")
            fixed = self.input("fixed", {"bad.txt": "fixed"}, base=a, repo=other)
            sh("git", "fetch", "-q", "origin", "fixed", cwd=self.repo)
            self.upload("take", [fixed])
            q.submit("take", [fixed], ["fixed"], resubmit=True)
            q.run_once()
        self.assertEqual(self.q.get("take")["state"], "landed")

    def test_policy_bundle_override_is_bounded_and_recorded(self):
        a = self.input("policy", {"kit/ci.py": self.q.show(self.base, "kit/ci.py") + "# update\n"})
        b = self.input("b", {"b.txt": "b"})
        self.upload("override", [a, b])
        with self.assertRaisesRegex(GrowError, "ship alone"):
            self.q.submit("override", [a, b])
        with self.assertRaisesRegex(GrowError, "300"):
            self.q.submit("override", [a, b], overrides=["x" * 301])
        request = self.q.submit("override", [a, b], overrides=["shared review"])
        self.assertEqual(request["overrides"], ["shared review"])

    def test_budget_counts_executions_not_cached_reads(self):
        self.q.config["ciBudgetMinutes"] = 1
        a = self.input("a", {"a.txt": "a"})
        b = self.input("b", {"b.txt": "b"})
        self.submit("initialize", [a])
        for sha in (self.base, a, b):
            with mock.patch.object(queue, "monotonic", side_effect=[0, 61]):
                self.q.run_ci(sha)
        budget = queue.read_json(self.q.state / "ci-budget.json")
        self.assertEqual(budget["streak"], 3)
        self.assertTrue(budget["finding"])
        self.q.run_ci(b)
        self.assertEqual(queue.read_json(self.q.state / "ci-budget.json"), budget)

    def test_repair_window_never_restarts_after_late_resubmit(self):
        a = self.input("a", {"bad.txt": "fail"})
        first = self.submit("repair", [a])
        self.q.run_once()
        self.advance(3601)
        fixed = self.input("fixed", {"bad.txt": "fixed"}, a)
        late = self.submit("repair", [fixed], resubmit=True)
        self.q.transition(late, "failed", "another check failed")
        self.advance(100)
        newer = self.input("newer", {"extra.txt": "x"}, fixed)
        retried = self.submit("repair", [newer], resubmit=True)
        self.assertEqual(retried["originalOrder"], first["order"])
        self.assertGreater(retried["order"], late["order"])

    def test_intent_before_transaction_recovers_or_fails_only_its_request(self):
        a = self.input("a", {"bad.txt": "fail"})
        self.submit("repair", [a])
        self.q.run_once()
        fixed = self.input("fixed", {"bad.txt": "fixed"}, a)
        self.upload("repair", [fixed])
        with mock.patch.object(self.q, "transaction", side_effect=RuntimeError("crash before transaction")):
            with self.assertRaises(RuntimeError):
                self.q.submit("repair", [fixed], resubmit=True)
        self.assertEqual(rev("refs/queue/requests/repair/1", str(self.remote)), a)
        # Ref corruption prevents this journal's recovery, without stopping another request.
        sh("git", "update-ref", "refs/queue/requests/repair/1", self.base, a, cwd=self.remote)
        b = self.input("b", {"b.txt": "b"})
        self.submit("survivor", [b])
        self.assertIn("recovery failed", self.q.get("repair")["reason"])
        self.q.run_once()
        self.assertEqual(self.q.get("repair")["state"], "failed")
        self.assertEqual(self.q.get("survivor")["state"], "landed")
