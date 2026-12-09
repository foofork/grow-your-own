"""Scenarios S-04-1 … S-04-10 (spec/04-claims.md). Time is simulated by patching claims.now."""
from __future__ import annotations

import contextlib
import io
import os
import time
from unittest import mock

from helpers import RepoTest, sh

from grow import claims
from grow.common import read_record

MACHINE_A, MACHINE_B = "m-aaaaaaaaaaaa", "m-bbbbbbbbbbbb"
HOUR = 3600


class ClaimsTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.t0 = int(time.time())
        self.clock = self.t0
        patcher = mock.patch.object(claims, "now", lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.other = self.clone("other")

    def run_as(self, machine: str, session: str, path, *argv: str, at: int | None = None):
        """Run a claims command as machine/session in path; return (exit code, stdout, stderr)."""
        if at is not None:
            self.clock = at
        os.environ["GROW_MACHINE"] = machine
        os.environ["GROW_SESSION"] = session
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = claims.main(list(argv), cwd=str(path))
        return code, out.getvalue(), err.getvalue()

    def remote_ref(self, ref: str) -> str:
        return sh("git", "ls-remote", str(self.remote), ref, cwd=self.tmp)

    def remote_record(self, ref: str) -> dict:
        sh("git", "fetch", "-q", "origin", f"+{ref}:{ref}", cwd=self.repo)
        return read_record(ref, cwd=str(self.repo))

    def push_branch(self, branch: str, commits: int, date: int | None = None) -> None:
        sh("git", "checkout", "-q", "-b", branch, cwd=self.repo)
        env = {"GIT_COMMITTER_DATE": f"@{date} +0000", "GIT_AUTHOR_DATE": f"@{date} +0000"} if date else {}
        with mock.patch.dict(os.environ, env):
            for n in range(commits):
                self.commit(self.repo, {f"{branch}/{n}.txt": str(n)}, f"{branch} {n}")
        sh("git", "push", "-q", "origin", branch, cwd=self.repo)
        sh("git", "checkout", "-q", "main", cwd=self.repo)

    def test_S_04_1_first_claim_wins(self):
        first = self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "a")
        second = self.run_as(MACHINE_B, "s-b", self.other, "claim", "X", "--branch", "x", "--note", "b")
        self.assertEqual(first[0], 0, first)
        self.assertEqual(second[0], 1, second)
        self.assertIn(MACHINE_A, second[2])
        self.assertEqual(self.remote_record("refs/claims/X")["by"], MACHINE_A)

    def test_S_04_2_closed_item_refused(self):
        self.commit(self.repo, {"work/closed/X.md": "---\nid: X\nstate: done\n---\n"}, "close X")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        code, _out, err = self.run_as(MACHINE_A, "s-a", self.other, "claim", "X", "--branch", "x", "--note", "n")
        self.assertEqual(code, 1, err)
        self.assertIn("closed", err)
        self.assertEqual(self.remote_ref("refs/claims/X"), "")

    def test_S_04_3_heartbeat_throttled(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n")
        self.assertEqual(self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook")[0], 0)
        written = self.remote_ref("refs/claims/session/s-a")
        self.assertTrue(written)
        self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook", at=self.t0 + 100)
        self.assertEqual(self.remote_ref("refs/claims/session/s-a"), written)

    def test_S_04_4_heartbeat_only_when_holding(self):
        self.assertEqual(self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook")[0], 0)
        self.assertEqual(self.remote_ref("refs/claims/session/*"), "")

    def test_S_04_5_branch_activity_counts(self):
        old = self.t0 - 2 * HOUR
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n", at=old)
        self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook", at=old)
        self.push_branch("x", 1, date=self.t0 - 600)
        code, out, _err = self.run_as(MACHINE_B, "s-b", self.other, "list", "--refresh", at=self.t0)
        self.assertEqual(code, 0)
        row = next(line.split("\t") for line in out.splitlines() if line.startswith("X\t"))
        self.assertEqual(row[5], "live", out)

    def test_S_04_6_quiet_and_pushed_resume(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n")
        self.push_branch("x", 3, date=self.t0)
        code, out, err = self.run_as(MACHINE_B, "s-b", self.other, "takeover", "X", "--note", "holder quiet",
                                     at=self.t0 + 61 * 60)
        self.assertEqual(code, 0, err)
        self.assertIn("verdict resume", out)
        record = self.remote_record("refs/claims/X")
        self.assertEqual((record["by"], record["session"]), (MACHINE_B, "s-b"))
        self.assertEqual(record["previous"], MACHINE_A)
        self.assertEqual(record["reason"], "holder quiet")
        self.assertEqual(record["previousSince"], claims.utc(self.t0))

    def test_S_04_7_keep_blocks_takeover(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n", at=self.t0 - 3 * HOUR)
        self.run_as(MACHINE_B, "s-b", self.other, "nudge", "X", "--note", "still on it?", at=self.t0 - 2 * HOUR)
        self.run_as(MACHINE_A, "s-a", self.repo, "answer", "X", "keep", at=self.t0 - 30 * 60)
        takeover = ("takeover", "X", "--note", "t")
        self.assertEqual(self.run_as(MACHINE_B, "s-b", self.other, *takeover, at=self.t0)[0], 1)
        self.run_as(MACHINE_B, "s-b", self.other, "nudge", "X", "--note", "again?", at=self.t0)
        self.assertEqual(self.run_as(MACHINE_B, "s-b", self.other, *takeover, at=self.t0 + 59 * 60)[0], 1)
        code, _out, err = self.run_as(MACHINE_B, "s-b", self.other, *takeover, at=self.t0 + 60 * 60)
        self.assertEqual(code, 0, err)

    def test_S_04_8_lock_not_freed_by_time(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "staging", "--branch", "", "--note", "deploy",
                    at=self.t0 - 5 * HOUR)
        code, _out, err = self.run_as(MACHINE_B, "s-b", self.other, "takeover", "staging", "--note", "t",
                                      at=self.t0)
        self.assertEqual(code, 1)
        self.assertIn("lock", err)
        self.assertEqual(self.remote_record("refs/claims/staging")["by"], MACHINE_A)

    def test_S_04_9_unpushed_work_protected(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n", at=self.t0)
        (self.repo / "draft.txt").write_text("not pushed\n")
        self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook", at=self.t0)
        self.assertTrue(self.remote_record("refs/claims/session/s-a")["dirty"])
        unreachable = mock.patch.object(claims, "presence", lambda machine, cwd=None: {"reachable": False})
        with unreachable:
            code, _out, err = self.run_as(MACHINE_B, "s-b", self.other, "takeover", "X", "--note", "t",
                                          at=self.t0 + 2 * HOUR)
        self.assertEqual(code, 1)
        self.assertIn("owner must decide", err)
        self.assertEqual(self.remote_record("refs/claims/X")["by"], MACHINE_A)

    def test_S_04_10_dependency_needs_landing(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "bx", "--note", "n")
        self.push_branch("bx", 1)
        self.assertEqual(self.run_as(MACHINE_A, "s-a", self.repo, "release", "X")[0], 0)
        res = self.run_as(MACHINE_A, "s-a", self.repo, "claim", "Y", "--branch", "by", "--note", "n",
                    "--after", "X", "bx")
        self.assertEqual(res[0], 0, res)
        record = read_record("refs/claims/Y", cwd=str(self.repo))
        self.assertEqual(claims.dependencies_satisfied(record, cwd=str(self.repo)), ["X", "bx"])
        sh("git", "merge", "-q", "--ff-only", "origin/bx", cwd=self.repo)
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        sh("git", "fetch", "-q", "origin", cwd=self.repo)
        # Landing the branch satisfies the entry naming it; the released claim ID stays unknown.
        self.assertEqual(claims.dependencies_satisfied(record, cwd=str(self.repo)), ["X"])

    def test_S_04_11_aged_nudge_keeps_unpushed_work(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n", at=self.t0)
        (self.repo / "draft.txt").write_text("not pushed\n")
        self.run_as(MACHINE_A, "s-a", self.repo, "heartbeat", "--hook", at=self.t0)
        self.run_as(MACHINE_B, "s-b", self.other, "nudge", "X", "--note", "still on it?", at=self.t0 + 60)
        with mock.patch.object(claims, "presence", lambda machine, cwd=None: None):  # reachability unknown
            code, _out, err = self.run_as(MACHINE_B, "s-b", self.other, "takeover", "X", "--note", "t",
                                          at=self.t0 + 60 + 61 * 60)
        self.assertEqual(code, 1)
        self.assertIn("owner must decide", err)

    def test_S_04_12_takeover_keeps_bundle(self):
        self.run_as(MACHINE_A, "s-a", self.repo, "claim", "X", "--branch", "x", "--note", "n",
                    "--bundle", "search", "--position", "2", at=self.t0 - 3 * HOUR)
        self.run_as(MACHINE_B, "s-b", self.other, "nudge", "X", "--note", "?", at=self.t0 - 2 * HOUR)
        code, out, err = self.run_as(MACHINE_B, "s-b", self.other, "takeover", "X", "--note", "stalled",
                                     at=self.t0)
        self.assertEqual(code, 0, err)
        self.assertIn("verdict free", out)
        record = self.remote_record("refs/claims/X")
        self.assertEqual((record["by"], record["previous"], record["reason"]), (MACHINE_B, MACHINE_A, "stalled"))
        self.assertEqual((record["bundle"], record["position"], record["nudges"]), ("search", 2, []))

    def test_S_04_13_network_timeout_is_rerunnable(self):
        sh("git", "remote", "set-url", "origin", "ssh://example.invalid/repo.git", cwd=self.other)
        env = {"GIT_SSH_COMMAND": "sh -c 'sleep 30'", "GROW_NETWORK_SECONDS": "1"}
        with mock.patch.dict(os.environ, env):
            code, _out, err = self.run_as(MACHINE_B, "s-b", self.other, "claim", "X", "--branch", "x",
                                          "--note", "n", at=self.t0)
        self.assertEqual(code, 75, err)
