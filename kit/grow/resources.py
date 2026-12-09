"""Resources: admission, start caps, the heavy lock and the sweep (spec/10-resources.md).

Usage:
  grow admit [--for agent|heavy|check] [--no-settle]
      Prints `ok`, `wait <reason>` or `refuse <reason>`; exit 0, 75 (wait), 1 (refuse),
      2 (a floor cannot be measured). --for check|heavy also prints the start caps.
  grow heavy-lock [--class C] [--priority agent|ship] [--exclusive] [--log PATH] -- CMD...
      Runs CMD when a heavy slot is free; exits with CMD's code (128+N for signal N),
      1 when refused, 75 when an exclusive turn waited past exclusiveWaitMinutes.
  grow sweep [--dry-run]
      Frees only what this system created; exit 4 naming what could not be freed.
  grow resources settings|slots [--class C]

Settings come from the profile (GROW_PROFILE, else the `profile` setting, else constrained), then
.grow/config.json, then GROW_<NAME>. Extra settings: `cacheRoots` (repository-relative build cache
directories the sweep may prune, default []).

Injection points (replace them in tests or a host integration):
  probe                 Probe instance: snapshot(path), live_agents(cwd), own_idle(tree), boot_id()
  clock(), sleep(s)     every wait reads them
  HEAVY_DIR             heavy-lock root (default <tmp>/grow-heavy)
  sweep_trees(cwd, free_bytes) -> int   finished-tree step of the sweep (default: trees.sweep)
  fill_admit(ctx, occupied) -> (bool, reason)   drop-in for fill.admit

Local state:
  <common>/grow/sweep-manifest.json  {"schema": 1, "temp": [{"path", "pid", "at"}]} temp paths grow made
  <common>/grow/sweep.log            rotating sweep log (1 MiB x 3)
  <tmp>/grow-heavy/<class>/          ticket files, .lock, evidence.json (host-local)
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import platform
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

from . import common
from .common import EXIT_CLEANUP, EXIT_HOST, EXIT_INTERRUPTED, EXIT_OK, EXIT_VERDICT, GrowError, git

GiB = 1024 ** 3
MiB = 1024 ** 2
EXIT_WAIT = EXIT_INTERRUPTED

PROFILES = {
    "constrained": {"memReservePct": 20, "diskReservePct": 5, "maxLoadPerCpu": 0.75, "maxPressure": 25,
                    "maxSwapGiB": 4, "settleSeconds": 30, "maxAgents": 3, "workerGiB": 8,
                    "heavyAgeSeconds": 1200, "treeComfortGiB": 4, "cacheDays": 14, "cacheCapGiB": 4,
                    "exclusiveWaitMinutes": 60},
    "workstation": {"memReservePct": 15, "diskReservePct": 5, "maxLoadPerCpu": 1.0, "maxPressure": 40,
                    "maxSwapGiB": 8, "settleSeconds": 30, "maxAgents": 6, "workerGiB": 4,
                    "heavyAgeSeconds": 1200, "treeComfortGiB": 16, "cacheDays": 14, "cacheCapGiB": 20,
                    "exclusiveWaitMinutes": 60},
    "ci-rich": {"memReservePct": 10, "diskReservePct": 5, "maxLoadPerCpu": 1.5, "maxPressure": 60,
                "maxSwapGiB": 8, "settleSeconds": 15, "maxAgents": 12, "workerGiB": 2,
                "heavyAgeSeconds": 600, "treeComfortGiB": 64, "cacheDays": 30, "cacheCapGiB": 100,
                "exclusiveWaitMinutes": 30},
}
CRITICAL_PRESSURE = 90       # an OS pressure reading at or above this refuses at once
SETTLE_POLL = 5.0
TICKET_POLL = 0.5
TICKET_STALE = 120
IDLE_RSS = 512 * MiB
IDLE_CPU = 5.0
EVIDENCE_DAYS, EVIDENCE_MAX = 7, 20
TEMP_AGE, TEMP_QUIET_LOW = 2 * 3600, 15 * 60
SWEEP_SECONDS = 15.0
LOG_BYTES, LOG_KEEP = 1 * MiB, 3

clock = time.time
sleep = time.sleep
HEAVY_DIR: pathlib.Path | None = None


# --- settings ------------------------------------------------------------------------------

def _env_name(key: str) -> str:
    return "GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper()


def settings(cwd: str | None = None) -> dict:
    """Profile floors, then .grow/config.json, then GROW_<NAME>."""
    file: dict = {}
    try:
        path = common.toplevel(cwd) / ".grow" / "config.json"
        if path.exists():
            file = json.loads(path.read_text(encoding="utf-8"))
    except (GrowError, OSError, ValueError):
        file = {}
    profile = os.environ.get("GROW_PROFILE") or file.get("profile") or "constrained"
    if profile not in PROFILES:
        raise GrowError(f"unknown profile {profile!r}; use one of {', '.join(PROFILES)}", EXIT_HOST)
    values = {**PROFILES[profile], "cacheRoots": []}
    values.update({k: file[k] for k in values if k in file})
    for key, default in list(values.items()):
        env = os.environ.get(_env_name(key), os.environ.get(_env_name(key.replace("GiB", "Gib"))))
        if env is None:
            continue
        try:
            values[key] = ([x.strip() for x in env.split(",") if x.strip()] if isinstance(default, list)
                           else float(env) if isinstance(default, float) else int(float(env)))
        except ValueError as exc:
            raise GrowError(f"invalid {_env_name(key)}={env!r}", EXIT_HOST) from exc
    values["profile"] = profile
    return values


# --- probe -----------------------------------------------------------------------------------

@dataclass
class Snapshot:
    mem_total: int | None = None
    mem_available: int | None = None
    disk_total: int | None = None
    disk_free: int | None = None
    load1: float | None = None
    cpus: int = 1
    pressure: float | None = None      # 0-100; None where the OS gives no signal
    swap_used: int | None = None        # bytes; None where unknown


@dataclass
class Proc:
    pid: int
    name: str
    rss: int
    cpu: float = 0.0
    cwd: str | None = None


def _run(args: list[str], timeout: float = 5) -> str | None:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


class Probe:
    """Live machine state. Every reader returns None (unknown) rather than guessing."""

    def snapshot(self, path: str | os.PathLike) -> Snapshot:
        snap = Snapshot(cpus=os.cpu_count() or 1)
        try:
            disk = shutil.disk_usage(path)
            snap.disk_total, snap.disk_free = disk.total, disk.free
        except OSError:
            pass
        if hasattr(os, "getloadavg"):
            try:
                snap.load1 = os.getloadavg()[0]
            except OSError:
                pass
        if platform.system() == "Darwin":
            self._darwin(snap)
        else:
            self._linux(snap)
        return snap

    def _linux(self, snap: Snapshot) -> None:
        try:
            info = {}
            for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0]) * 1024
            snap.mem_total, snap.mem_available = info.get("MemTotal"), info.get("MemAvailable")
            if "SwapTotal" in info:
                snap.swap_used = info["SwapTotal"] - info.get("SwapFree", 0)
        except (OSError, ValueError, IndexError):
            pass
        try:
            line = pathlib.Path("/proc/pressure/memory").read_text().splitlines()[0]
            snap.pressure = float(re.search(r"avg10=([\d.]+)", line).group(1))
        except (OSError, AttributeError, IndexError, ValueError):
            pass

    def _darwin(self, snap: Snapshot) -> None:
        total = _run(["sysctl", "-n", "hw.memsize"])
        vm = _run(["vm_stat"])
        if total and vm:
            try:
                page = int(re.search(r"page size of (\d+)", vm).group(1))
                pages = {m.group(1): int(m.group(2)) for m in re.finditer(r"Pages ([\w ]+?):\s+(\d+)", vm)}
                free = sum(pages.get(k, 0) for k in ("free", "inactive", "speculative", "purgeable"))
                snap.mem_total, snap.mem_available = int(total), free * page
            except (AttributeError, ValueError):
                pass
        level = _run(["sysctl", "-n", "kern.memorystatus_level"])
        if level and level.strip().isdigit():
            snap.pressure = float(100 - int(level.strip()))
        swap = _run(["sysctl", "-n", "vm.swapusage"])
        m = re.search(r"used = ([\d.]+)([MG])", swap or "")
        if m:
            snap.swap_used = int(float(m.group(1)) * (GiB if m.group(2) == "G" else MiB))

    def processes(self) -> list[Proc] | None:
        out = _run(["ps", "-axo", "pid=,rss=,%cpu=,comm="])
        if out is None:
            return None
        procs = []
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) == 4 and parts[0].isdigit():
                try:
                    procs.append(Proc(int(parts[0]), os.path.basename(parts[3].strip()),
                                      int(parts[1]) * 1024, float(parts[2])))
                except ValueError:
                    continue
        cwds = self._cwds()
        if cwds is None:
            return None
        for p in procs:
            p.cwd = cwds.get(p.pid)
        return procs

    def _cwds(self) -> dict[int, str] | None:
        proc_root = pathlib.Path("/proc")
        if proc_root.is_dir():
            result = {}
            for entry in proc_root.iterdir():
                if entry.name.isdigit():
                    try:
                        result[int(entry.name)] = os.readlink(entry / "cwd")
                    except OSError:
                        continue
            return result
        out = _run(["lsof", "-n", "-P", "-d", "cwd", "-Fpn"], timeout=10)
        if out is None:
            return None
        result, pid = {}, None
        for line in out.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid is not None:
                result[pid] = line[1:]
        return result

    def live_agents(self, cwd: str | None) -> int:
        """Trees of this repository (other than the main checkout) with a live process inside.

        Unknown means alive: if processes cannot be read, every tree counts."""
        trees = _worktrees(cwd)[1:]
        if not trees:
            return 0
        procs = self.processes()
        if procs is None:
            return len(trees)
        return sum(any(p.cwd and _inside(p.cwd, t) for p in procs) for t in trees)

    def own_idle(self, tree: str) -> list[Proc] | None:
        """Idle processes over 512 MiB working inside this tree, other than this process family."""
        procs = self.processes()
        if procs is None:
            return None
        mine = {os.getpid(), os.getppid()}
        return [p for p in procs if p.pid not in mine and p.cwd and _inside(p.cwd, tree)
                and p.rss > IDLE_RSS and p.cpu < IDLE_CPU]

    def boot_id(self) -> str | None:
        try:
            return pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            out = _run(["sysctl", "-n", "kern.boottime"])
            m = re.search(r"sec = (\d+)", out or "")
            return m.group(1) if m else None


probe = Probe()


def _inside(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _worktrees(cwd: str | None) -> list[str]:
    out = git("worktree", "list", "--porcelain", cwd=cwd, check=False).stdout
    return [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]


# --- admission --------------------------------------------------------------------------------

@dataclass
class Decision:
    verdict: str                       # ok | wait | refuse
    reasons: list[str] = field(default_factory=list)
    snap: Snapshot | None = None
    host: bool = False                 # refused because a floor could not be measured

    @property
    def line(self) -> str:
        return self.verdict if self.verdict == "ok" else f"{self.verdict} {'; '.join(self.reasons)}"

    @property
    def code(self) -> int:
        if self.verdict == "ok":
            return EXIT_OK
        if self.verdict == "wait":
            return EXIT_WAIT
        return EXIT_HOST if self.host else EXIT_VERDICT


def _gib(n: float) -> str:
    return f"{n / GiB:.1f} GiB"


def evaluate(snap: Snapshot, s: dict, kind: str, agents: int | None = None) -> Decision:
    """One measurement against the floors. Persistent problems refuse; momentary ones wait."""
    unknown = [name for name, value in (("memory", snap.mem_available), ("memory", snap.mem_total),
                                        ("disk", snap.disk_free), ("disk", snap.disk_total),
                                        ("load", snap.load1)) if value is None]
    if unknown:
        return Decision("refuse", [f"cannot measure {', '.join(sorted(set(unknown)))}"], snap, host=True)
    refuse, wait = [], []
    disk_floor = snap.disk_total * s["diskReservePct"] / 100
    if snap.disk_free < disk_floor:
        refuse.append(f"disk: {_gib(snap.disk_free)} free, reserve {_gib(disk_floor)}")
    if snap.swap_used is not None and snap.swap_used > s["maxSwapGiB"] * GiB:
        refuse.append(f"swap: {_gib(snap.swap_used)} used, limit {s['maxSwapGiB']} GiB")
    if snap.pressure is not None and snap.pressure >= CRITICAL_PRESSURE:
        refuse.append(f"pressure: critical ({snap.pressure:.0f})")
    if refuse:
        return Decision("refuse", refuse, snap)
    reserve = snap.mem_total * s["memReservePct"] / 100
    if snap.mem_available < reserve:
        wait.append(f"memory: {_gib(snap.mem_available)} free, reserve {_gib(reserve)}")
    per_cpu = snap.load1 / max(1, snap.cpus)
    if per_cpu > s["maxLoadPerCpu"]:
        wait.append(f"load: {per_cpu:.2f} per CPU, limit {s['maxLoadPerCpu']}")
    if snap.pressure is not None and snap.pressure > s["maxPressure"]:
        wait.append(f"pressure: {snap.pressure:.0f}, limit {s['maxPressure']}")
    if kind == "agent" and agents is not None and agents >= s["maxAgents"]:
        wait.append(f"agents: {agents} live, ceiling maxAgents {s['maxAgents']}")
    return Decision("wait", wait, snap) if wait else Decision("ok", [], snap)


def admit(cwd: str | None = None, kind: str = "agent", settle: bool = True, s: dict | None = None) -> Decision:
    """Measure now; give momentary problems up to settleSeconds to clear (new starts only)."""
    s = s or settings(cwd)
    path = cwd or os.getcwd()

    def measure() -> Decision:
        return evaluate(probe.snapshot(path), s, kind, probe.live_agents(cwd) if kind == "agent" else None)

    decision = measure()
    deadline = clock() + (s["settleSeconds"] if settle else 0)
    while decision.verdict == "wait" and clock() < deadline:
        sleep(min(SETTLE_POLL, deadline - clock()))
        decision = measure()
    return decision


def caps(snap: Snapshot, s: dict) -> dict:
    """Start caps from headroom: free memory above the reserve."""
    headroom = max(0, (snap.mem_available or 0) - (snap.mem_total or 0) * s["memReservePct"] / 100)
    workers = max(1, int(headroom // (s["workerGiB"] * GiB)))
    container = int(min(4 * GiB, max(512 * MiB, headroom / 2)))
    if headroom >= 16 * GiB and snap.cpus >= 16:
        lanes = 4
    elif headroom >= 8 * GiB and snap.cpus >= 8:
        lanes = 2
    else:
        lanes = 1
    return {"workers": workers, "heavy": min(2, workers), "containerMiB": container // MiB, "lanes": lanes}


class LoadThrottle:
    """Above 1.5 load per CPU start one step at a time; resume parallel starts below 1.25."""

    HIGH, LOW = 1.5, 1.25

    def __init__(self):
        self.throttled = False

    def may_start(self, running: int, load_per_cpu: float) -> bool:
        if self.throttled and load_per_cpu < self.LOW:
            self.throttled = False
        elif not self.throttled and load_per_cpu > self.HIGH:
            self.throttled = True
        return running == 0 or not self.throttled


def fill_admit(ctx, occupied: set[str]) -> tuple[bool, str]:
    """Drop-in for fill.admit: live admission for one more agent, without settling."""
    s = settings(ctx.cwd)
    if len(occupied) >= s["maxAgents"]:
        return False, f"{len(occupied)} of maxAgents {s['maxAgents']} slots in use"
    decision = evaluate(probe.snapshot(ctx.cwd or os.getcwd()), s, "agent",
                        max(len(occupied), probe.live_agents(ctx.cwd)))
    return decision.verdict == "ok", decision.line


# --- heavy lock -------------------------------------------------------------------------------

def heavy_root() -> pathlib.Path:
    return HEAVY_DIR or pathlib.Path(tempfile.gettempdir()) / "grow-heavy"


def class_dir(cls: str) -> pathlib.Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", cls):
        raise GrowError(f"invalid heavy class {cls!r}")
    path = heavy_root() / cls
    path.mkdir(parents=True, exist_ok=True)
    return path


def _pid_dead(pid) -> bool:
    """Only a definite 'no such process' is dead; unknown means alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def read_tickets(directory: pathlib.Path, prune: bool = True) -> list[dict]:
    """Live tickets, oldest first. Stale ones (owner dead or not refreshed for 120 s) are removed."""
    tickets, t = [], clock()
    for path in sorted(directory.glob("t-*.json")):
        try:
            ticket = json.loads(path.read_text(encoding="utf-8"))
            refreshed = float(ticket["refreshed"])
        except (OSError, ValueError, KeyError, TypeError):
            try:
                refreshed, ticket = path.stat().st_mtime, None
            except OSError:
                continue
        if t - refreshed > TICKET_STALE or (ticket and _pid_dead(ticket.get("pid"))):
            if prune:
                path.unlink(missing_ok=True)
            continue
        if ticket:
            ticket["path"] = str(path)
            tickets.append(ticket)
    return sorted(tickets, key=lambda x: x["created"])


def queue_order(waiting: list[dict], t: float, age: float) -> list[dict]:
    """Ship tickets go ahead of agent tickets, unless the agent has waited longer than age."""
    def key(ticket: dict):
        first = ticket["priority"] == "ship" or t - ticket["created"] / 1e9 > age
        return (0 if first else 1, ticket["created"])
    return sorted(waiting, key=key)


def may_run(me: dict, tickets: list[dict], slots: int, t: float, age: float) -> bool:
    running = [x for x in tickets if x["state"] == "running" and x["path"] != me["path"]]
    if any(x.get("exclusive") for x in running):
        return False
    order = queue_order([x for x in tickets if x["state"] == "waiting"], t, age)
    index = next(i for i, x in enumerate(order) if x["path"] == me["path"])
    if any(x.get("exclusive") for x in order[:index]):
        return False
    if me.get("exclusive"):
        return not running and index == 0
    return index < slots - len(running)


@dataclass
class Evidence:
    boot: str | None
    ram: int
    samples: list[dict]           # {"at", "seconds", "peak"} solo runs
    unsafe_at: float = 0.0


def load_evidence(directory: pathlib.Path, ram: int) -> Evidence:
    """Missing, corrupt, another boot or another RAM size: no evidence."""
    boot = probe.boot_id()
    try:
        data = json.loads((directory / "evidence.json").read_text(encoding="utf-8"))
        if data.get("schema") == 1 and boot and data.get("boot") == boot and data.get("ram") == ram:
            cutoff = clock() - EVIDENCE_DAYS * 86400
            samples = [x for x in data["samples"] if float(x["at"]) >= cutoff][-EVIDENCE_MAX:]
            return Evidence(boot, ram, samples, float(data.get("unsafeAt", 0)))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return Evidence(boot, ram, [])


def save_evidence(directory: pathlib.Path, ev: Evidence) -> None:
    data = {"schema": 1, "boot": ev.boot, "ram": ev.ram, "samples": ev.samples[-EVIDENCE_MAX:],
            "unsafeAt": ev.unsafe_at}
    tmp = directory / f".evidence-{os.getpid()}"
    tmp.write_text(common.dumps(data), encoding="utf-8")
    os.replace(tmp, directory / "evidence.json")


def slots(snap: Snapshot, s: dict, ev: Evidence) -> tuple[int, str]:
    """1, or 2 when the evidence earns a second slot. Returns (slots, why)."""
    if not snap.mem_total or snap.mem_total < 22 * GiB:
        return 1, "RAM below 22 GiB"
    good = [x for x in ev.samples if x["at"] > ev.unsafe_at and x["seconds"] > 5]
    if len(good) < 3:
        return 1, f"{len(good)} of 3 recent solo runs over 5 s"
    peak = max(x["peak"] for x in good)
    budget = max(4 * GiB, peak * 1.25 + 512 * MiB)
    need = 2 * budget + snap.mem_total * s["memReservePct"] / 100 + 2 * GiB
    if snap.mem_total < need or (snap.mem_available or 0) < need:
        return 1, f"budget {_gib(budget)} needs {_gib(need)} total and free"
    if snap.swap_used is None or snap.swap_used > GiB:
        return 1, "swap above 1 GiB or unknown"
    if snap.pressure is not None and snap.pressure > s["maxPressure"]:
        return 1, "pressure not low"
    return 2, f"earned: {len(good)} solo runs, budget {_gib(budget)}"


class Ticket:
    def __init__(self, directory: pathlib.Path, priority: str, exclusive: bool):
        created = time.time_ns()
        self.path = directory / f"t-{created}-{os.getpid()}.json"
        self.data = {"pid": os.getpid(), "priority": priority, "exclusive": exclusive,
                     "created": int(clock() * 1e9), "refreshed": clock(), "state": "waiting"}
        self.write()

    def write(self) -> None:
        self.data["refreshed"] = clock()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(common.dumps(self.data), encoding="utf-8")
        os.replace(tmp, self.path)

    def remove(self) -> None:
        self.path.unlink(missing_ok=True)


class _Flock:
    def __init__(self, path: pathlib.Path):
        self.handle = open(path, "a+")

    def __enter__(self):
        import fcntl
        fcntl.flock(self.handle, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.handle.close()


def heavy_lock(cmd: list[str], cls: str = "default", priority: str = "agent", log: str | None = None,
               exclusive: bool = False, cwd: str | None = None) -> int:
    if not cmd:
        raise GrowError("heavy-lock needs a command after --")
    if os.environ.get("GROW_HEAVY_HELD") == "1":
        return _run_child(cmd, log, None, None, None)
    s = settings(cwd)
    directory = class_dir(cls)
    try:
        tree = str(common.toplevel(cwd))
    except GrowError:
        tree = cwd or os.getcwd()
    ticket = Ticket(directory, priority, exclusive)
    deadline = clock() + s["exclusiveWaitMinutes"] * 60 if exclusive else None
    try:
        while True:
            with _Flock(directory / ".lock"):
                tickets = read_tickets(directory)
                me = next((x for x in tickets if x["path"] == str(ticket.path)), None)
                if me is None:                       # pruned as stale while we slept: rejoin
                    ticket.write()
                    continue
                snap = probe.snapshot(cwd or os.getcwd())
                n, _why = slots(snap, s, load_evidence(directory, snap.mem_total or 0))
                if may_run(me, tickets, n, clock(), s["heavyAgeSeconds"]):
                    decision = evaluate(snap, s, "heavy")
                    if decision.verdict == "refuse":
                        raise GrowError(f"heavy-lock: refuse {'; '.join(decision.reasons)}",
                                        EXIT_HOST if decision.host else EXIT_VERDICT)
                    if decision.verdict == "ok":
                        ticket.data["state"] = "running"
                        ticket.write()
                        solo = not any(x["state"] == "running" for x in tickets if x["path"] != str(ticket.path))
                        break
                    if any(r.startswith(("memory", "pressure")) for r in decision.reasons):
                        own = probe.own_idle(tree)
                        if own:
                            names = ", ".join(f"{p.name} (pid {p.pid}, {_gib(p.rss)})" for p in own)
                            raise GrowError(f"heavy-lock: refuse self-deadlock: your own idle processes "
                                            f"hold the memory this waits on: {names}; stop them first")
                ticket.write()
            if deadline is not None and clock() >= deadline:
                raise GrowError(f"heavy-lock: exclusive turn not free after {s['exclusiveWaitMinutes']} min",
                                EXIT_INTERRUPTED)
            sleep(TICKET_POLL)
        return _run_child(cmd, log, ticket, directory, s if solo else None)
    finally:
        ticket.remove()


def _run_child(cmd: list[str], log: str | None, ticket: Ticket | None, directory: pathlib.Path | None,
               solo_settings: dict | None) -> int:
    """Run CMD; refresh the ticket; record solo evidence and the exit file."""
    env = {**os.environ, "GROW_HEAVY_HELD": "1"}
    out = open(log, "wb") if log else None
    stop = threading.Event()
    unsafe = []
    started = clock()

    def refresher():
        while not stop.wait(2.0):
            if ticket:
                ticket.write()
            if solo_settings is not None and directory is not None:
                snap = probe.snapshot(os.getcwd())
                if snap.mem_total and snap.mem_available is not None and \
                        snap.mem_available < snap.mem_total * solo_settings["memReservePct"] / 100:
                    unsafe.append(clock())
                if any(x["state"] == "running" and x["path"] != str(ticket.path) for x in read_tickets(directory, False)):
                    unsafe.append(-1.0)        # no longer solo: do not record this run

    thread = threading.Thread(target=refresher, daemon=True)
    thread.start()
    try:
        try:
            proc = subprocess.run(cmd, env=env, stdout=out, stderr=subprocess.STDOUT if out else None)
            code = proc.returncode
        except OSError as exc:
            print(f"heavy-lock: cannot run {cmd[0]}: {exc}", file=sys.stderr)
            code = EXIT_HOST
    finally:
        stop.set()
        thread.join()
        if out:
            out.close()
    sig = -code if code < 0 else None
    exit_code = 128 + sig if sig else code
    if log:
        import hashlib
        digest = hashlib.sha256(pathlib.Path(log).read_bytes()).hexdigest()
        pathlib.Path(log + ".exit.json").write_text(
            common.dumps({"exit": exit_code, "signal": sig, "logSha256": digest}), encoding="utf-8")
    if solo_settings is not None and directory is not None:
        with _Flock(directory / ".lock"):
            snap = probe.snapshot(os.getcwd())
            ev = load_evidence(directory, snap.mem_total or 0)
            real_unsafe = [x for x in unsafe if x > 0]
            if real_unsafe:
                ev.unsafe_at = max(real_unsafe)
            seconds = clock() - started
            if not unsafe and code == 0 and seconds > 5 and ev.boot:
                ev.samples.append({"at": clock(), "seconds": round(seconds, 1),
                                   "peak": _children_maxrss()})
            save_evidence(directory, ev)
    return exit_code


def _children_maxrss() -> int:
    """Peak resident size of the largest child so far, in bytes: an upper bound, so the budget errs high."""
    value = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return value if platform.system() == "Darwin" else value * 1024


# --- sweep ---------------------------------------------------------------------------------------

def manifest_path(cwd: str | None) -> pathlib.Path:
    return common.state_dir(cwd) / "sweep-manifest.json"


def load_manifest(cwd: str | None) -> dict:
    try:
        data = json.loads(manifest_path(cwd).read_text(encoding="utf-8"))
        if data.get("schema") == 1 and isinstance(data.get("temp"), list):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"schema": 1, "temp": []}


def save_manifest(cwd: str | None, data: dict) -> None:
    path = manifest_path(cwd)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(common.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def register_temp(path: str | os.PathLike, cwd: str | None = None, pid: int | None = None) -> None:
    """Record a temp path this system created, so the sweep may free it later."""
    data = load_manifest(cwd)
    entry = {"path": str(pathlib.Path(path).resolve()), "pid": pid or os.getpid(), "at": int(clock())}
    data["temp"] = [e for e in data["temp"] if e.get("path") != entry["path"]] + [entry]
    save_manifest(cwd, data)


def make_temp(prefix: str, cwd: str | None = None) -> pathlib.Path:
    path = pathlib.Path(tempfile.mkdtemp(prefix=f"grow-{prefix}-"))
    register_temp(path, cwd)
    return path


def _has_git(path: pathlib.Path) -> bool:
    if not path.is_dir():
        return False
    for root, dirs, files in os.walk(path):
        if ".git" in dirs or ".git" in files:
            return True
    return False


def _newest_mtime(path: pathlib.Path) -> float:
    newest = path.lstat().st_mtime
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
                except OSError:
                    continue
    return newest


def _size(path: pathlib.Path) -> int:
    if not path.is_dir() or path.is_symlink():
        return path.lstat().st_size
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _remove(path: pathlib.Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def sweep_trees(cwd: str | None, free_bytes: int | None) -> int:
    """Finished trees (spec 06): delegated to the trees module where it is adopted."""
    try:
        from . import trees
    except ImportError:
        print("trees: not in this copy of the kit; skipped")
        return EXIT_OK
    return trees.sweep(cwd or os.getcwd(), free_bytes)


class SweepLog:
    def __init__(self, cwd: str | None):
        self.path = common.state_dir(cwd) / "sweep.log"

    def write(self, line: str) -> None:
        print(line)
        try:
            if self.path.exists() and self.path.stat().st_size >= LOG_BYTES:
                for i in range(LOG_KEEP - 1, 0, -1):
                    older = self.path.with_name(f"sweep.log.{i}")
                    if older.exists():
                        os.replace(older, self.path.with_name(f"sweep.log.{i + 1}"))
                os.replace(self.path, self.path.with_name("sweep.log.1"))
                self.path.with_name(f"sweep.log.{LOG_KEEP}").unlink(missing_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"{common.utc(int(clock()))} {line}\n")
        except OSError:
            pass


def sweep(cwd: str | None = None, dry_run: bool = False) -> int:
    s = settings(cwd)
    root = common.toplevel(cwd)
    log = SweepLog(cwd)
    snap = probe.snapshot(str(root))
    low = snap.disk_total is None or snap.disk_free is None or \
        snap.disk_free < snap.disk_total * s["diskReservePct"] / 100
    deadline = clock() + SWEEP_SECONDS
    failed: list[str] = []
    freed = 0

    def delete(path: pathlib.Path, why: str) -> bool:
        nonlocal freed
        if clock() >= deadline:
            return False
        if _has_git(path):
            log.write(f"kept {path}: contains .git")
            return False
        size = _size(path)
        if dry_run:
            log.write(f"would remove {path} ({why})")
            return True
        try:
            _remove(path)
        except OSError as exc:
            failed.append(f"{path}: {exc.strerror or exc}")
            return False
        freed += size
        log.write(f"removed {path} ({why}, {size // MiB} MiB)")
        return True

    # 1. heavy tickets whose owner died or went quiet
    if heavy_root().is_dir():
        for directory in heavy_root().iterdir():
            if directory.is_dir():
                read_tickets(directory, prune=not dry_run)

    # 2. temp paths this system recorded
    data = load_manifest(cwd)
    keep = []
    limit = TEMP_QUIET_LOW if low else TEMP_AGE
    for entry in data["temp"]:
        path = pathlib.Path(entry.get("path", ""))
        if not path.is_absolute() or not os.path.lexists(path):
            continue
        try:
            quiet = clock() - _newest_mtime(path)
        except OSError:
            keep.append(entry)
            continue
        if not _pid_dead(entry.get("pid")) or quiet < limit or not delete(path, f"temp, quiet {int(quiet // 60)} min"):
            keep.append(entry)
    if not dry_run:
        data["temp"] = keep
        save_manifest(cwd, data)

    # 3. build caches under this repository's own cache roots
    for name in s["cacheRoots"]:
        cache = (root / name).resolve()
        if not _inside(str(cache), str(root)) or cache == root:
            log.write(f"cache root {name}: outside this repository; not touched")
            continue
        if not cache.is_dir():
            continue
        entries = []
        for child in cache.iterdir():
            try:
                entries.append((_newest_mtime(child), _size(child), child))
            except OSError:
                continue
        entries.sort()
        cutoff = clock() - s["cacheDays"] * 86400
        total = sum(e[1] for e in entries)
        for mtime, size, child in entries:
            over = total > s["cacheCapGiB"] * GiB
            if mtime < cutoff or over:
                if delete(child, "cache older than cacheDays" if mtime < cutoff else "cache over cacheCapGiB"):
                    total -= size

    # 4. finished trees (spec 06 owns which ones)
    if not dry_run and clock() < deadline:
        free = None if snap.disk_free is None else snap.disk_free + freed
        try:
            if sweep_trees(cwd, free) == EXIT_CLEANUP:
                failed.append("finished trees")
        except GrowError as exc:
            log.write(f"trees: {exc}; kept")
    if clock() >= deadline:
        log.write(f"sweep: {SWEEP_SECONDS:.0f} s deletion budget spent; the rest waits for the next run")

    after = probe.snapshot(str(root))
    if after.disk_total and after.disk_free is not None and \
            after.disk_free < after.disk_total * s["diskReservePct"] / 100:
        log.write("disk still below reserve after sweep: investigate runaway growth, do not just prune")
    if failed:
        for line in failed:
            log.write(f"sweep: cleanup failed: {line}")
        return EXIT_CLEANUP
    log.write(f"sweep done: {freed // MiB} MiB freed")
    return EXIT_OK


# --- commands ---------------------------------------------------------------------------------------

def cmd_admit(a, cwd) -> int:
    s = settings(cwd)
    decision = admit(cwd, a.kind, settle=not a.no_settle, s=s)
    print(decision.line)
    if decision.verdict == "ok" and a.kind in ("check", "heavy") and decision.snap:
        c = caps(decision.snap, s)
        print(f"caps workers={c['workers']} heavy={c['heavy']} containerMiB={c['containerMiB']} lanes={c['lanes']}")
    return decision.code


def cmd_heavy(a, cwd) -> int:
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    return heavy_lock(cmd, a.cls, a.priority, a.log, a.exclusive, cwd)


def cmd_settings(a, cwd) -> int:
    print(json.dumps(settings(cwd), sort_keys=True))
    return EXIT_OK


def cmd_slots(a, cwd) -> int:
    s = settings(cwd)
    snap = probe.snapshot(cwd or os.getcwd())
    n, why = slots(snap, s, load_evidence(class_dir(a.cls), snap.mem_total or 0))
    print(f"slots {n}: {why}")
    return EXIT_OK


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow resources")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("admit")
    c.add_argument("--for", dest="kind", choices=["agent", "heavy", "check"], default="agent")
    c.add_argument("--no-settle", action="store_true", help="answer from one measurement")
    c.set_defaults(func=cmd_admit)
    c = sub.add_parser("heavy-lock")
    c.add_argument("--class", dest="cls", default="default")
    c.add_argument("--priority", choices=["agent", "ship"],
                   default=os.environ.get("GROW_HEAVY_PRIORITY", "agent"))
    c.add_argument("--exclusive", action="store_true", help="exclusive turn for measured work")
    c.add_argument("--log")
    c.add_argument("cmd", nargs=argparse.REMAINDER)
    c.set_defaults(func=cmd_heavy)
    c = sub.add_parser("sweep")
    c.add_argument("--dry-run", action="store_true")
    c.set_defaults(func=lambda a, cwd: sweep(cwd, a.dry_run))
    c = sub.add_parser("settings")
    c.set_defaults(func=cmd_settings)
    c = sub.add_parser("slots")
    c.add_argument("--class", dest="cls", default="default")
    c.set_defaults(func=cmd_slots)
    return p


def main(argv: list[str], cwd: str | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        return a.func(a, cwd)
    except GrowError as exc:
        return common.fail(str(exc), exc.code)


def main_admit(argv: list[str]) -> int:
    return main(["admit", *argv])


def main_heavy(argv: list[str]) -> int:
    return main(["heavy-lock", *argv])


def main_sweep(argv: list[str]) -> int:
    return main(["sweep", *argv])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
