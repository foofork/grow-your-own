"""Scenarios S-10-1 ... S-10-7 (spec/10-resources.md): admission, heavy lock, slots and sweep."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import pathlib
import sys

from helpers import RepoTest, sh

from grow import resources

GiB = resources.GiB


class Clock:
    def __init__(self, t: float = 1_765_275_300.0):
        self.t = t
        self.slept: list[float] = []

    def time(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class FakeProbe(resources.Probe):
    """Fixed machine numbers: 16 GiB RAM, 8 CPUs, quiet unless a test says otherwise."""

    def __init__(self, **snap):
        base = dict(mem_total=16 * GiB, mem_available=10 * GiB, disk_total=500 * GiB, disk_free=200 * GiB,
                    load1=0.5, cpus=8, pressure=5.0, swap_used=0)
        base.update(snap)
        self.snap = resources.Snapshot(**base)
        self.agents = 0
        self.idle: list[resources.Proc] = []

    def snapshot(self, path):
        return dataclasses.replace(self.snap)

    def live_agents(self, cwd):
        return self.agents

    def own_idle(self, tree):
        return list(self.idle)

    def boot_id(self):
        return "boot-1"


class ResourcesTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self._saved = (resources.probe, resources.clock, resources.sleep, resources.HEAVY_DIR, resources.sweep_trees)
        resources.clock, resources.sleep = self.clock.time, self.clock.sleep
        resources.HEAVY_DIR = self.tmp / "heavy"
        os.environ["GROW_PROFILE"] = "constrained"

    def tearDown(self):
        (resources.probe, resources.clock, resources.sleep, resources.HEAVY_DIR, resources.sweep_trees) = self._saved
        super().tearDown()

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = resources.main(list(argv), cwd=str(self.repo))
        return code, out.getvalue(), err.getvalue()

    # S-10-1
    def test_S_10_1_live_state_not_counts(self):
        resources.probe = FakeProbe(mem_available=2 * GiB)      # reserve is 20% of 16 GiB = 3.2 GiB
        resources.probe.agents = 1                               # below maxAgents 3
        start = self.clock.t
        code, out, _ = self.run_main("admit", "--for", "agent")
        self.assertEqual(code, resources.EXIT_WAIT, out)
        self.assertTrue(out.startswith("wait memory"), out)
        self.assertNotIn("agents", out)
        self.assertEqual(self.clock.t - start, 30)               # settleSeconds of the constrained profile

    # S-10-2
    def test_S_10_2_disk_refuses_at_once(self):
        resources.probe = FakeProbe(disk_free=10 * GiB, mem_available=1 * GiB)  # 2% free; memory also low
        code, out, _ = self.run_main("admit", "--for", "heavy")
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("refuse disk"), out)
        self.assertEqual(self.clock.slept, [])

    # S-10-3
    def test_S_10_3_ship_before_agent_but_no_starvation(self):
        directory = resources.class_dir("default")
        t = self.clock.t

        def ticket(name: str, priority: str, waited: float) -> None:
            (directory / f"t-{name}.json").write_text(json.dumps(
                {"pid": os.getpid(), "priority": priority, "exclusive": False, "state": "waiting",
                 "created": int((t - waited) * 1e9), "refreshed": t}))

        ticket("1-agent", "agent", 1300)
        ticket("2-ship", "ship", 0)
        tickets = resources.read_tickets(directory)
        agent, ship = sorted(tickets, key=lambda x: x["priority"])
        self.assertTrue(resources.may_run(agent, tickets, 1, t, 1200))
        self.assertFalse(resources.may_run(ship, tickets, 1, t, 1200))
        # Control: an agent that has waited less than heavyAgeSeconds is passed by the ship.
        (directory / "t-1-agent.json").unlink()
        ticket("1-agent", "agent", 100)
        tickets = resources.read_tickets(directory)
        agent, ship = sorted(tickets, key=lambda x: x["priority"])
        self.assertFalse(resources.may_run(agent, tickets, 1, t, 1200))
        self.assertTrue(resources.may_run(ship, tickets, 1, t, 1200))

    # S-10-4
    def test_S_10_4_self_deadlock_refused(self):
        resources.probe = FakeProbe(mem_available=2 * GiB)
        resources.probe.idle = [resources.Proc(4242, "Simulator", 3 * GiB)]
        marker = self.tmp / "ran"
        code, _out, err = self.run_main("heavy-lock", "--", sys.executable, "-c",
                                        f"open({str(marker)!r}, 'w').close()")
        self.assertEqual(code, 1, err)
        self.assertIn("self-deadlock", err)
        self.assertIn("Simulator (pid 4242", err)
        self.assertFalse(marker.exists())
        self.assertEqual(list(resources.class_dir("default").glob("t-*.json")), [])

    # S-10-5
    def test_S_10_5_second_slot_needs_evidence(self):
        s = resources.settings(str(self.repo))
        snap = resources.Snapshot(mem_total=32 * GiB, mem_available=28 * GiB, disk_total=1, disk_free=1,
                                  load1=0.1, cpus=16, pressure=5.0, swap_used=0)
        run = {"seconds": 60.0, "peak": 2 * GiB}
        two = resources.Evidence("boot-1", 32 * GiB, [dict(run, at=self.clock.t - i) for i in range(2)])
        self.assertEqual(resources.slots(snap, s, two)[0], 1)
        three = resources.Evidence("boot-1", 32 * GiB, [dict(run, at=self.clock.t - i) for i in range(3)])
        self.assertEqual(resources.slots(snap, s, three)[0], 2)          # control: evidence earns it
        # The journal is bound to the boot and the exact RAM size: another RAM size means no evidence.
        resources.probe = FakeProbe()
        directory = resources.class_dir("default")
        resources.save_evidence(directory, three)
        self.assertEqual(len(resources.load_evidence(directory, 32 * GiB).samples), 3)
        self.assertEqual(resources.load_evidence(directory, 64 * GiB).samples, [])

    # S-10-6
    def test_S_10_6_foreign_caches_untouched(self):
        old = self.clock.t - 40 * 86400
        foreign = self.tmp / "lang-cache"
        (foreign / "pkg").mkdir(parents=True)
        (foreign / "pkg" / "big.bin").write_bytes(b"x" * 4096)
        own = self.repo / "build-cache"
        (own / "stale").mkdir(parents=True)
        (own / "stale" / "obj.o").write_bytes(b"y" * 1024)
        for path in (foreign / "pkg" / "big.bin", foreign / "pkg", foreign, own / "stale" / "obj.o", own / "stale"):
            os.utime(path, (old, old))
        (self.repo / ".grow").mkdir()
        (self.repo / ".grow" / "config.json").write_text(json.dumps({"cacheRoots": ["build-cache", "../lang-cache"]}))
        resources.probe = FakeProbe(disk_free=5 * GiB)                    # 1%: below diskReservePct
        trees_called = []
        resources.sweep_trees = lambda cwd, free: trees_called.append(free) or 0
        code, out, err = self.run_main("sweep")
        self.assertEqual(code, 0, out + err)
        self.assertTrue((foreign / "pkg" / "big.bin").exists())
        self.assertEqual((foreign / "pkg" / "big.bin").stat().st_size, 4096)
        self.assertIn("../lang-cache: outside this repository; not touched", out)
        self.assertFalse((own / "stale").exists())                         # its own cache entry is pruned
        self.assertEqual(len(trees_called), 1)
        self.assertIn("investigate runaway growth", out)

    # S-10-7
    def test_S_10_7_unknown_liveness_keeps_the_tree(self):
        from grow import trees
        tree = self.tmp.resolve() / "repo-trees" / "pkg"
        sh("git", "worktree", "add", "-q", "-b", "pkg", str(tree), "main", cwd=self.repo)
        sh("git", "push", "-q", "origin", "pkg", cwd=self.repo)
        agents = pathlib.Path(sh("git", "rev-parse", "--git-common-dir", cwd=self.repo))
        agents = (self.repo / agents if not agents.is_absolute() else agents) / "grow" / "agents"
        agents.mkdir(parents=True)
        (agents / "pkg.json").write_text(json.dumps(
            {"name": "pkg", "branch": "pkg", "tree": str(tree), "items": [], "role": "handoff",
             "pid": None, "startedAt": 1, "launchedBy": "fill"}))
        resources.probe = FakeProbe(disk_free=5 * GiB)
        saved = trees.processes_inside
        trees.processes_inside = lambda path: None                          # process table unreadable
        try:
            code, out, err = self.run_main("sweep")
        finally:
            trees.processes_inside = saved
        self.assertTrue(tree.is_dir(), out + err)
        self.assertTrue((tree / "README.md").exists())
        self.assertIn("pkg: remove tree: process inside or process state unknown", out)
        self.assertNotIn("unknown state", out)                              # finished: the liveness rule kept it
        self.assertEqual(code, 0, out + err)


class CapsTest(RepoTest):
    def test_caps_and_load_throttle(self):
        s = resources.PROFILES["workstation"]
        snap = resources.Snapshot(mem_total=64 * GiB, mem_available=40 * GiB, cpus=16)
        caps = resources.caps(snap, s)            # headroom 40 - 9.6 = 30.4 GiB
        self.assertEqual(caps, {"workers": 7, "heavy": 2, "containerMiB": 4096, "lanes": 4})
        throttle = resources.LoadThrottle()
        self.assertTrue(throttle.may_start(0, 3.0))       # the first step always starts
        self.assertFalse(throttle.may_start(1, 1.6))
        self.assertFalse(throttle.may_start(1, 1.3))      # hysteresis: still above 1.25
        self.assertTrue(throttle.may_start(1, 1.2))
