"""Scenarios S-11-1 ... S-11-5 (spec/11-monitoring.md): watch, health, attention and failure logs."""
from __future__ import annotations

import contextlib
import io
import json
import pathlib

from helpers import RepoTest, sh

from grow import monitor

T0 = 1_765_275_300


class MonitorTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.t = T0
        self.slept: list[float] = []
        self._saved = (monitor.now, monitor.sleep, monitor.free_slots, monitor.ready_packages, monitor.queue_source)
        monitor.now = lambda: self.t
        monitor.sleep = self.slept.append
        monitor.free_slots = lambda ctx: 0
        monitor.ready_packages = lambda ctx: []

    def tearDown(self):
        (monitor.now, monitor.sleep, monitor.free_slots, monitor.ready_packages, monitor.queue_source) = self._saved
        super().tearDown()

    def configure(self, config: dict) -> None:
        (self.repo / ".grow").mkdir(exist_ok=True)
        (self.repo / ".grow" / "config.json").write_text(json.dumps(config))

    def queue_state(self) -> pathlib.Path:
        """The test's bare remote doubles as the queue host's bare repository (host `local`)."""
        self.configure({"queueHost": "local", "queueRepo": str(self.remote)})
        path = self.remote / "grow-queue" / "requests"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def request(self, folder: pathlib.Path, name: str, state: str, order: int, inputs: list[str],
                since: int, reason: str | None = None) -> None:
        (folder / f"{name}.json").write_text(json.dumps(
            {"schema": 1, "name": name, "state": state, "inputs": inputs, "branches": ["b"], "order": order,
             "owner": "m-test00000001", "reason": reason, "stateTimes": {state: since}, "at": since}))

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = monitor.main(list(argv), cwd=str(self.repo))
        return code, out.getvalue(), err.getvalue()

    # S-11-1
    def test_S_11_1_failed_source_is_not_empty(self):
        self.configure({"queueHost": "local", "queueRepo": str(self.tmp / "unreachable.git")})
        attempts = []
        real = monitor.queue_source

        def counted(ctx):
            attempts.append(1)
            return real(ctx)

        monitor.queue_source = counted
        code, out, _err = self.run_main("watch")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(out.splitlines()[-1].split(":")[0], "watch stopped")
        self.assertIn("queue:", out)
        self.assertNotIn("watching:", out)          # no baseline, so no empty queue view
        self.assertNotIn("0 active", out)

    # S-11-2
    def test_S_11_2_debounce(self):
        folder = self.queue_state()
        self.request(folder, "search-1209a", "preparing", 1, ["a" * 40], T0 - 20 * 60)
        code, first, _ = self.run_main("watch", "--once")
        self.assertEqual(code, 0, first)
        self.t += 5 * 60
        code, second, _ = self.run_main("watch", "--once")
        self.assertEqual(code, 0, second)
        stalls = [x for x in (first + second).splitlines() if x.startswith("queue stalled: search-1209a")]
        self.assertEqual(len(stalls), 1, first + second)
        self.assertTrue(first.startswith("watching:"))
        self.assertTrue(second.startswith("watching:"))
        state = json.loads((self.repo / ".git" / "grow" / "watch.json").read_text())
        self.assertEqual(state["schema"], 1)

    # S-11-3
    def test_S_11_3_idle_slots(self):
        monitor.free_slots = lambda ctx: 1
        monitor.ready_packages = lambda ctx: [("search", 2)]
        code, out, _ = self.run_main("health")                 # the package becomes ready now
        self.assertEqual(code, 0)
        self.assertNotIn("idle slots", out)
        self.t += 3 * 60
        code, out, _ = self.run_main("health")
        self.assertEqual(code, 0)
        self.assertIn("idle slots: 1 free agent slot(s) for 3 min", out)
        self.assertIn("search (2 ready)", out)

    # S-11-4
    def test_S_11_4_stop_after_absorbed_inputs(self):
        landed = self.commit(self.repo, {"fix.txt": "fix\n"}, "fix")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        sh("git", "checkout", "-q", "-b", "search", "HEAD~1", cwd=self.repo)
        stray = self.commit(self.repo, {"search.txt": "s\n"}, "search")
        sh("git", "push", "-q", "origin", "search", cwd=self.repo)
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        folder = self.queue_state()
        self.request(folder, "fix-1209a", "failed", 1, [landed], T0 - 600, "unit failed")
        self.request(folder, "fix-1209b", "landed", 2, [landed], T0 - 300)
        self.request(folder, "search-1209a", "conflict", 3, [stray], T0 - 200, "merge conflict: x")
        self.request(folder, "search-1209b", "submitted", 4, [stray], T0)
        code, out, err = self.run_main("attention")
        self.assertEqual(code, 0, err)
        self.assertNotIn("fix-1209a", out)
        self.assertIn("stopped request search-1209a conflict: merge conflict: x (later: search-1209b)", out)
        # The same count is what the startup brief shows (brief.queue_attention drop-in).
        from grow.common import load_config
        self.assertEqual(monitor.attention_count(self.repo, load_config(str(self.repo)), 10), 1)

    # S-11-5
    def test_S_11_5_logs_stay_private(self):
        other = self.tmp / "other-tree"
        sh("git", "worktree", "add", "-q", "-b", "other", str(other), "main", cwd=self.repo)
        before = {p: sh("git", "status", "--porcelain", "--ignored", cwd=p) for p in (self.repo, other)}
        output = "collecting\nprivate body line\nERROR search index missing\n" + "x" * 5_000_000
        report = monitor.record_run(str(self.repo), "c" * 40, [{"name": "unit", "seconds": 212, "tier": "fast"}],
                                    [{"phase": "unit", "command": "unit:search", "exitCode": 1, "output": output}])
        common = (self.repo / ".git").resolve()
        logs = list((common / "grow" / "failures").glob("*.log"))
        self.assertEqual(len(logs), 1)
        self.assertLessEqual(len(logs[0].read_text()), 4_000_100)
        after = {p: sh("git", "status", "--porcelain", "--ignored", cwd=p) for p in (self.repo, other)}
        self.assertEqual(before, after)
        data = json.loads(report.read_text())
        self.assertTrue(report.resolve().is_relative_to(common / "grow" / "metrics"))
        self.assertEqual(data["failures"][0]["firstError"], "ERROR search index missing")
        self.assertNotIn("private body line", report.read_text())
        self.assertEqual(data["slowest"], ["unit"])
