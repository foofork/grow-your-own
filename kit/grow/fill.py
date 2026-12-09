"""Fill: put the next ready packages into free agent slots (spec/03-work-items.md#fill).

Usage: grow fill [--apply] | --disable REASON | --enable

Without --apply it prints the plan and changes nothing. With --apply it launches each pick.
It reads the next-up list and items from main's copy, never the working tree.

Injection points (patch them in tests or replace them in a host integration):
  admit(ctx, occupied)   -> (bool, reason). Room for one more agent? The default counts live agents
                            (agent records whose process is alive, plus this run's picks) against
                            maxAgents. Replace it with spec 10 admission when that exists.
  launch(ctx, pick)      -> None. Starts the package. Raise Refused(capacity=True) for a capacity
                            refusal (fill exits 0), GrowError for any other refusal (fill exits 1).
                            The default claims every ready item of the package on branch pick.name
                            with grow.claims; it starts no agent. Wire it to the tree launcher
                            (spec 06: launch NAME --item ... in the handoff role) to start one.
  capabilities(ctx)      -> set[str]. This host's capabilities: the machine record's `capabilities`
                            (spec 09) plus the `capabilities` setting.

Local state under <common dir>/grow/:
  fill-disabled          {"at", "by", "reason"} while fill is switched off
  fill.lock              non-blocking lock; a second fill exits 0
  agents/<name>.json     agent records (spec 06), read for live agents, held items and trees
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass

from . import claims, common, items
from .common import EXIT_INTERRUPTED, EXIT_OK, EXIT_VERDICT, GrowError, git, read_record, rev


class Refused(GrowError):
    def __init__(self, message: str, capacity: bool = False):
        super().__init__(message, EXIT_OK if capacity else EXIT_VERDICT)
        self.capacity = capacity


@dataclass
class Pick:
    name: str            # tree and branch name
    package: str
    items: list[str]     # the package's ready items
    paths: list[str]
    options: dict        # where / model / effort from the next-up line


def tree_name(package: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", package.lower())).strip("-") or "package"


# --- host state -------------------------------------------------------------------------

def pid_alive(pid) -> bool:
    """Unknown means alive (spec 10): only a definite 'no such process' counts as dead."""
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def live_agents(ctx: claims.Ctx) -> list[dict]:
    folder = ctx.state / "agents"
    records = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            record = {"name": path.stem}           # unreadable: counts as alive
        record.setdefault("name", path.stem)
        if pid_alive(record.get("pid")):
            records.append(record)
    return records


def worktree_names(ctx: claims.Ctx) -> set[str]:
    out = git("worktree", "list", "--porcelain", cwd=ctx.cwd, check=False).stdout
    names = set()
    for line in out.splitlines():
        if line.startswith("worktree "):
            names.add(os.path.basename(line[len("worktree "):].rstrip("/")))
        elif line.startswith("branch refs/heads/"):
            names.add(line[len("branch refs/heads/"):])
    return names


def capabilities(ctx: claims.Ctx) -> set[str]:
    caps = set(items.setting(ctx.config, "capabilities"))
    ref = f"refs/machines/{ctx.me}"
    if rev(ref, ctx.cwd):
        caps |= set((read_record(ref, ctx.cwd) or {}).get("capabilities", []))
    return caps


def admit(ctx: claims.Ctx, occupied: set[str]) -> tuple[bool, str]:
    """Live admission (part 10) when available and admission is live; otherwise a maxAgents count."""
    resources = None
    if ctx.config.get("admission", "live") == "live":
        try:
            from . import resources
        except ImportError:
            pass
    if resources is not None:
        return resources.fill_admit(ctx, occupied)
    limit = int(ctx.config["maxAgents"])
    if len(occupied) >= limit:
        return False, f"{len(occupied)} of maxAgents {limit} slots in use"
    return True, ""


def launch(ctx: claims.Ctx, pick: Pick) -> None:
    """fillLaunch "agents" (default): start the package's agent in its own tree (part 06), which
    claims every item itself. "claim": only claim the items, for an orchestrator that starts agents."""
    if ctx.config.get("fillLaunch", "agents") == "agents":
        try:
            from . import trees
        except ImportError:
            trees = None
        if trees is not None:
            argv = [pick.name, "--package", pick.package]
            for key in ("model", "effort"):
                if pick.options.get(key):
                    argv += [f"--{key}", str(pick.options[key])]
            code = trees.main_launch(argv) if ctx.cwd is None else _in_dir(ctx.cwd, trees.main_launch, argv)
            if code == EXIT_INTERRUPTED:
                raise Refused(f"launch of {pick.package} waits for room", capacity=True)
            if code:
                raise Refused(f"launch of {pick.package} refused (exit {code})")
            return
    done: list[str] = []
    for item_id in pick.items:
        code = claims.main(["claim", item_id, "--branch", pick.name, "--note", f"fill: package {pick.package}",
                            "--paths", *pick.paths], cwd=ctx.cwd)
        if code:
            for claimed in done:
                claims.main(["release", claimed], cwd=ctx.cwd)
            raise Refused(f"claiming {item_id} for {pick.package} failed; released {len(done)} claim(s)")
        done.append(item_id)


def _in_dir(cwd: str, func, argv: list[str]) -> int:
    previous = os.getcwd()
    os.chdir(cwd)
    try:
        return func(argv)
    finally:
        os.chdir(previous)


# --- choosing --------------------------------------------------------------------------------

def choose(entries, pkgs, caps, claimed, held, taken) -> tuple[Pick | None, list[str]]:
    """The first entry passing every test, and why each earlier entry was skipped."""
    skipped = []
    for entry in entries:
        pkg = pkgs.get(entry.name)
        where = entry.options.get("where", "either")
        name = tree_name(entry.name)
        member_ids = [m.id for m in pkg.members] if pkg else []
        if not pkg:
            reason = "unknown package"
        elif where != "either" and where not in caps:
            reason = f"needs where={where}"
        elif not pkg.ready:
            reason = "no ready items"
        elif busy := sorted(i for i in member_ids if i in claimed):
            reason = f"claimed: {', '.join(busy)}"
        elif busy := sorted(i for i in member_ids if i in held):
            reason = f"held by a running agent: {', '.join(busy)}"
        elif name in taken:
            reason = f"tree or agent {name} already exists"
        else:
            ready = [m for m in pkg.members if m.id in pkg.ready]
            paths = sorted({p for m in ready for p in m.meta.get("paths", [])})
            return Pick(name, entry.name, list(pkg.ready), paths, dict(entry.options)), skipped
        skipped.append(f"{entry.name}: {reason}")
    return None, skipped


@contextmanager
def nonblocking_lock(path):
    handle = open(path, "a+")
    try:
        try:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:                     # Windows
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        yield True
    finally:
        handle.close()


def run(ctx: claims.Ctx, apply: bool) -> int:
    if not claims.fetch(ctx, "refs/claims/*", "branches"):
        raise GrowError("cannot fetch claims; not filling blind", common.EXIT_HOST)
    claims.fetch(ctx, f"refs/machines/{ctx.me}")   # absent until spec 09 registers the machine
    store = items.main_store(ctx.cwd, ctx.config)
    bad = [p for i in store.items for p in i.errors]
    for line in bad:
        print(f"warning: {line}", file=sys.stderr)
    pkgs = items.packages(store)
    entries, warnings = items.expand(items.parse_next_up(items.read_next_up(store)), pkgs)
    for w in warnings:
        print(w, file=sys.stderr)
    claimed = set(claims.all_claims(ctx))
    agents = live_agents(ctx)
    held = {i for a in agents for i in a.get("items", [])}
    occupied = {a["name"] for a in agents}
    taken = occupied | worktree_names(ctx)
    caps = capabilities(ctx)
    launched = 0
    for _ in range(int(ctx.config["maxAgents"]) + 1):
        ok, reason = admit(ctx, occupied)
        if not ok:
            print(f"no room: {reason}")
            break
        pick, skipped = choose(entries, pkgs, caps, claimed, held, taken)
        for line in skipped:
            print(f"skip {line}")
        if not pick:
            print("nothing eligible")
            break
        extras = " ".join(f"{k}={v}" for k, v in pick.options.items())
        print(f"{'launch' if apply else 'plan'} {pick.package} as {pick.name}: {', '.join(pick.items)}"
              + (f" ({extras})" if extras else ""))
        if apply:
            try:
                launch(ctx, pick)
            except Refused as exc:
                if exc.capacity:
                    print(f"launch refused for capacity: {exc}")
                    return EXIT_OK
                raise
            launched += 1
        occupied.add(pick.name)
        taken.add(pick.name)
        claimed.update(pkgs[pick.package].ready)
    if apply:
        print(f"launched {launched}")
    return EXIT_OK


def main(argv: list[str], cwd: str | None = None) -> int:
    p = argparse.ArgumentParser(prog="grow fill")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="launch the picks (default: print the plan)")
    mode.add_argument("--disable", metavar="REASON")
    mode.add_argument("--enable", action="store_true")
    a = p.parse_args(argv)
    try:
        ctx = claims.Ctx(cwd)
        off = ctx.state / "fill-disabled"
        if a.disable is not None:
            if not a.disable.strip():
                raise GrowError("--disable needs a reason")
            off.write_text(common.dumps({"at": common.now(), "by": ctx.me, "reason": a.disable.strip()}))
            print(f"fill disabled: {a.disable.strip()}")
            return EXIT_OK
        if a.enable:
            off.unlink(missing_ok=True)
            print("fill enabled")
            return EXIT_OK
        if off.exists():
            try:
                reason = json.loads(off.read_text()).get("reason", "?")
            except (OSError, json.JSONDecodeError):
                reason = "unreadable fill-disabled file"
            print(f"fill is disabled: {reason}")
            return EXIT_OK
        with nonblocking_lock(ctx.state / "fill.lock") as got:
            if not got:
                print("another fill is running")
                return EXIT_OK
            return run(ctx, a.apply)
    except GrowError as exc:
        return common.fail(str(exc), exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
