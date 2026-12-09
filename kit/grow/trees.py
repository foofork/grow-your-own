"""Package trees and shared hand-offs (spec/06-trees-and-handoff.md).

Run with ``python3 -m grow.trees COMMAND ...`` until dispatcher entries are added.
``agents --watch`` is one observation/fallback pass, suitable for a host timer.
``cleanup --sweep`` reclaims finished trees under disk pressure; plain cleanup
retires landed agents. Unknown process, git or record state always keeps a tree.

Integration points: now(), processes_inside(tree), host_admission(ctx), sweep's
free_bytes argument. An admissionCommand argument list can call the part 10
host policy; without it the local disk/load/available-memory floors apply.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys

from . import claims, common, guards, harness, ready, scope
from .common import (EXIT_CLEANUP, EXIT_HOST, EXIT_INTERRUPTED, EXIT_OK, EXIT_VERDICT, GrowError,
                     git, make_record, read_record, rev, state_dir)

now = common.now
NAME = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
READY_COMMAND = re.compile(r"\b(?:grow|(?:[\w./-]*/)?grow\.py)\s+ready\b"
                           r"|\bpython(?:3(?:\.\d+)?)?\s+-m\s+grow\.ready\b")


def read_json(path: pathlib.Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    except (OSError, ValueError) as exc:
        raise GrowError(f"cannot read {path.name}: {exc}", EXIT_HOST) from exc


def write_json(path: pathlib.Path, value: dict) -> None:
    ready.write_json(path, value)


def worktrees(cwd: str) -> list[dict]:
    raw = git("worktree", "list", "--porcelain", "-z", cwd=cwd).stdout
    result, entry = [], {}
    for token in raw.split("\0"):
        if not token:
            if entry:
                result.append(entry)
                entry = {}
            continue
        key, _, value = token.partition(" ")
        entry[key] = value
    if entry:
        result.append(entry)
    return result


def config_for(cwd: str) -> dict:
    config = common.load_config(cwd)
    root = pathlib.Path(worktrees(cwd)[0]["worktree"])
    defaults = {"treesRoot": str(root.parent / (root.name + "-trees")), "treeComfortGiB": 4,
                "diskReservePct": 5, "memReservePct": 20, "maxLoadPerCpu": 0.75}
    for key, default in defaults.items():
        env = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
        config.setdefault(key, default)
        if env is not None:
            config[key] = str(env) if isinstance(default, str) else float(env)
    path = pathlib.Path(config["treesRoot"])
    config["treesRoot"] = str((root / path).resolve() if not path.is_absolute() else path.resolve())
    return config


def context(cwd: str) -> claims.Ctx:
    ctx = claims.Ctx(cwd)
    ctx.config = config_for(cwd)
    return ctx


def refresh(ctx: claims.Ctx) -> None:
    if not claims.fetch(ctx, "main", "branches", "refs/claims/*", "refs/handoffs/*", "refs/proofs/*"):
        raise GrowError("cannot refresh main, branches and records; keep existing state", EXIT_HOST)


def agent_path(name: str, cwd: str, retired: bool = False) -> pathlib.Path:
    if not NAME.fullmatch(name):
        raise GrowError(f"invalid tree name: {name!r}")
    return state_dir(cwd) / ("retired" if retired else "agents") / f"{name}.json"


def check_agent(record: dict, name: str) -> None:
    pid = record.get("pid")
    if (record.get("name") != name or not NAME.fullmatch(name)
            or not isinstance(record.get("tree"), str) or not record["tree"]
            or not isinstance(record.get("branch"), str) or not record["branch"]
            or not isinstance(record.get("items", []), list)
            or not all(isinstance(item, str) for item in record.get("items", []))
            or (pid is not None and (type(pid) is not int or pid <= 0))
            or ("reclaiming" in record and not isinstance(record["reclaiming"], str))):
        raise GrowError(f"invalid agent record: {name}; keep its tree", EXIT_HOST)


def load_agent(name: str, cwd: str) -> dict:
    record = read_json(agent_path(name, cwd))
    check_agent(record, name)
    return record


def agents(cwd: str, retired: bool = False) -> list[dict]:
    directory = state_dir(cwd) / ("retired" if retired else "agents")
    result = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = read_json(path)
            check_agent(record, path.stem)
            result.append(record)
        except GrowError:
            print(f"unknown agent record {path.name}; keep its tree")
    return result


@contextlib.contextmanager
def launch_lock(cwd: str):
    path = state_dir(cwd) / "trees.lock"
    try:
        path.mkdir()
    except FileExistsError:
        raise GrowError("tree operation already in progress; retry after its owner exits", EXIT_HOST)
    try:
        yield
    finally:
        path.rmdir()


def processes_inside(tree: pathlib.Path) -> bool | None:
    """All process working directories, including descendants left after a CLI exits."""
    tree = tree.resolve()
    proc_root = pathlib.Path("/proc")
    if proc_root.is_dir():
        unknown = False
        try:
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat = (entry / "stat").read_text()
                    if stat.split(") ", 1)[1].startswith("Z"):
                        continue
                    path = (entry / "cwd").resolve(strict=True)
                    if path == tree or tree in path.parents:
                        return True
                except FileNotFoundError:
                    continue  # process exited while reading it
                except (OSError, IndexError):
                    unknown = True
            return None if unknown else False
        except OSError:
            return None
    try:
        proc = subprocess.run(["lsof", "-n", "-P", "-a", "-d", "cwd", "-Fpn"],
                              capture_output=True, text=True, timeout=5)
        if proc.returncode or proc.stderr.strip():
            return None
        for line in proc.stdout.splitlines():
            if line.startswith("n/"):
                path = pathlib.Path(line[1:])
                if path == tree or tree in path.parents:
                    return True
        return False
    except (OSError, subprocess.SubprocessError):
        return None


def exited(record: dict) -> bool:
    return not harness.alive(record.get("pid")) and processes_inside(pathlib.Path(record["tree"])) is False


def host_admission(ctx: claims.Ctx) -> None:
    """Small local fallback; complete part 10 policy plugs in through admissionCommand."""
    config = ctx.config
    command = config.get("admissionCommand")
    live = config.get("admission", "live") == "live"
    resources = None
    if live and not command:
        try:
            from . import resources
        except ImportError:
            resources = None
    if resources is not None:  # part 10: full live admission
        decision = resources.admit(ctx.cwd, kind="agent", settle=False)
        if decision.verdict == "wait":
            raise GrowError("admission wait: " + "; ".join(decision.reasons), EXIT_INTERRUPTED)
        if decision.verdict != "ok":
            raise GrowError("admission refused: " + "; ".join(decision.reasons), EXIT_HOST if decision.host else EXIT_VERDICT)
    elif not live:
        pass  # admission "count": only the maxAgents ceiling below
    elif command:
        if not isinstance(command, list) or not all(isinstance(a, str) for a in command):
            raise GrowError("admissionCommand must be an argument list", EXIT_HOST)
        try:
            proc = subprocess.run(command, cwd=ctx.cwd, capture_output=True, text=True, timeout=ctx.net)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GrowError(f"admission unavailable: {exc}", EXIT_HOST) from exc
        if proc.returncode:
            raise GrowError("admission refused: " + ready.first_line(proc.stdout or proc.stderr))
    else:
        disk = shutil.disk_usage(ctx.cwd)
        if disk.free < disk.total * float(config["diskReservePct"]) / 100:
            raise GrowError("admission refused: disk below reserve")
        if hasattr(os, "getloadavg") and os.getloadavg()[0] / (os.cpu_count() or 1) > float(config["maxLoadPerCpu"]):
            raise GrowError("admission wait: load above ceiling")
        try:
            free, total = os.sysconf("SC_AVPHYS_PAGES"), os.sysconf("SC_PHYS_PAGES")
            if free >= 0 and total > 0 and free < total * float(config["memReservePct"]) / 100:
                raise GrowError("admission wait: available memory below reserve")
        except (ValueError, OSError):
            pass  # hosts without these counters use admissionCommand for memory pressure
    root = pathlib.Path(config["treesRoot"])
    live = sum(processes_inside(pathlib.Path(w["worktree"])) is not False
               for w in worktrees(ctx.cwd) if pathlib.Path(w["worktree"]).parent == root)
    if live >= int(config["maxAgents"]):
        raise GrowError("admission wait: maxAgents ceiling")


def metadata(text: str) -> dict[str, str]:
    """Only the simple front matter needed for package membership; not an item validator."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return {}
    result = {}
    for line in lines[1:]:
        if line == "---":
            return result
        key, separator, value = line.partition(":")
        if not separator or key in result:
            raise GrowError("malformed or duplicate item front matter")
        result[key] = value.strip()
    raise GrowError("unterminated item front matter")


def item_metadata(item: str, ctx: claims.Ctx) -> dict[str, str]:
    claims.validate_id(item)
    folder = ctx.config.get("workDir", "work/").rstrip("/")
    proc = git("show", f"{claims.main_sha(ctx)}:{folder}/open/{item}.md", cwd=ctx.cwd, check=False)
    return metadata(proc.stdout) if proc.returncode == 0 else {}


def item_list(info: dict[str, str], key: str) -> list[str]:
    value = info.get(key, "[]")
    if not (value.startswith("[") and value.endswith("]")):
        raise GrowError(f"item {key} must be a bracketed list")
    return [entry.strip() for entry in value[1:-1].split(",") if entry.strip()]


def package_items(package: str, ctx: claims.Ctx) -> list[str]:
    folder = ctx.config.get("workDir", "work/").rstrip("/")
    base = claims.main_sha(ctx)
    paths = git("ls-tree", "-r", "--name-only", base, "--", f"{folder}/open/", cwd=ctx.cwd).stdout.splitlines()
    result = []
    for path in paths:
        if not path.endswith(".md"):
            continue
        info = metadata(git("show", f"{base}:{path}", cwd=ctx.cwd).stdout)
        if info.get("plan") != package or info.get("who") != "agent" or info.get("state") != "open":
            continue
        dependencies = item_list(info, "needs")
        if all(claims.item_closed_on_main(ctx, n) for n in dependencies):
            result.append(info.get("id", pathlib.PurePosixPath(path).stem))
    if not result:
        raise GrowError(f"package {package!r} has no ready items on main")
    return sorted(set(result))


def check_items(items: list[str], ctx: claims.Ctx) -> None:
    existing = claims.all_claims(ctx)
    for item in items:
        claims.validate_id(item)
        if item in ctx.locks:
            raise GrowError(f"{item} is a lock, not a work item")
        if claims.item_closed_on_main(ctx, item):
            raise GrowError(f"work item {item} is closed on main")
        if item in existing:
            raise GrowError(f"{item} is held by {claims.holder_text(existing[item][1])}")
        info = item_metadata(item, ctx)
        if info and (info.get("state") != "open" or info.get("who") != "agent"):
            raise GrowError(f"{item}: only open agent items may be launched")
        if any(not claims.item_closed_on_main(ctx, dep) for dep in item_list(info, "needs")):
            raise GrowError(f"{item}: dependencies have not landed")


def acquire(items: list[str], branch: str, note: str, ctx: claims.Ctx) -> list[tuple[str, str | None, str]]:
    check_items(items, ctx)
    changes = []
    existing = claims.all_claims(ctx)
    for item in items:
        info = item_metadata(item, ctx)
        paths = item_list(info, "paths")
        for other, (_, held) in existing.items():
            shared = [p for p in paths for q in held.get("paths", []) if claims._overlap(p, q)]
            if shared and not claims.is_quiet(ctx, held):
                print(f"warning: paths {', '.join(sorted(set(shared)))} overlap live claim {other}", file=sys.stderr)
        stamp = now()
        record = {"by": ctx.me, "session": ctx.session, "branch": branch, "note": note,
                  "at": stamp, "since": claims.utc(stamp), "paths": paths, "after": item_list(info, "needs"),
                  "orchestrator": ctx.me, "nudges": []}
        changes.append((claims.claim_ref(item), make_record(record, claims.main_sha(ctx), ctx.cwd), ""))
    if changes and not claims.push(ctx, changes):
        raise GrowError("claim transaction lost to another writer; no package items acquired")
    for item in items:
        claims.mark(ctx, ctx.session, item, True)
    return changes


def check_brief(text: str, role: str, cwd: str) -> None:
    budgets = common.toplevel(cwd) / ".grow" / "budgets.json"
    cap = int(read_json(budgets).get("briefWords", 1600)) if budgets.exists() else 1600
    words = len(text.split())
    if words > cap:
        raise GrowError(f"brief has {words} words, exceeds {cap}; route detail to its owning document")
    if role == "handoff":
        logical, start = "", 1
        for number, line in enumerate(text.splitlines(), 1):
            if not logical:
                start = number
            continued = line.rstrip().endswith("\\")
            logical += (line.rstrip()[:-1] if continued else line).strip() + " "
            if continued:
                continue
            if READY_COMMAND.search(logical):
                raise GrowError(f"brief:{start}: handoff role contains the ready command")
            logical = ""
        if READY_COMMAND.search(logical):
            raise GrowError(f"brief:{start}: handoff role contains the ready command")


def configure_tree(path: pathlib.Path, record: dict, ctx: claims.Ctx) -> None:
    if record.get("workspace", "code") == "docs":
        git("sparse-checkout", "set", "--cone", "--", *ctx.config.get("docsPaths", ["docs", "scripts", "work", ".grow"]), cwd=str(path))
        # A --no-checkout worktree has no index for sparse-checkout to populate.
        git("read-tree", "-mu", "HEAD", cwd=str(path))
    exclude = common.common_dir(ctx.cwd) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if "/.grow/private/" not in text.splitlines():
        exclude.write_text(text.rstrip() + "\n/.grow/private/\n", encoding="utf-8")


def start_agent(record: dict, tool: dict, prompt: str, cwd: str, resume: bool = False) -> None:
    attempt = int(record.get("attempt", 0)) + 1
    path = state_dir(cwd) / "prompts" / f"{record['name']}-{attempt}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt, encoding="utf-8")
    log = state_dir(cwd) / "logs" / f"{record['name']}-{attempt}.log"
    adapter = harness.Adapter(tool, log)
    model, effort = record.get("model", ""), record.get("effort", "medium")
    record.update(attempt=attempt, log=str(log), harness=tool["name"], status="starting")
    write_json(agent_path(record["name"], cwd), record)
    pid = (adapter.resume(record["name"], str(path), tree=record["tree"], model=model, effort=effort)
           if resume else adapter.start(record["tree"], str(path), model, effort))
    record.update(pid=pid, pidIdentity=harness.process_identity(pid), startedAt=now(), status="running")
    write_json(agent_path(record["name"], cwd), record)


def launch(args, cwd: str) -> int:
    ctx = context(cwd)
    path = pathlib.Path(ctx.config["treesRoot"]) / args.name
    agent_path(args.name, cwd)  # validate before constructing any side effects
    with launch_lock(cwd):
        refresh(ctx)
        records = agents(cwd)
        if agent_path(args.name, cwd).exists() or agent_path(args.name, cwd, True).exists() or path.exists():
            raise GrowError(f"tree or record already exists for {args.name}")
        if args.package and any(r.get("package") == args.package for r in records):
            raise GrowError(f"package {args.package} already has a tree")
        items = package_items(args.package, ctx) if args.package else sorted(set(args.item))
        check_items(items, ctx)
        memberships = {item_metadata(item, ctx).get("plan") for item in items} - {None, ""}
        if len(memberships) > 1:
            raise GrowError("items span several packages; use one tree per package")
        package = args.package or next(iter(memberships), None)
        if package and any(r.get("package") == package for r in records):
            raise GrowError(f"package {package} already has a tree")
        branch = args.branch or ctx.config.get("branchTemplate", "{name}").replace("{name}", args.name)
        if branch == ctx.config["mainBranch"] or git("check-ref-format", "--branch", branch, cwd=cwd, check=False).returncode:
            raise GrowError(f"invalid package branch: {branch}")
        if rev(f"refs/heads/{branch}", cwd) or claims.branch_tip(ctx, branch):
            raise GrowError(f"branch {branch} already exists; resume its recorded package")
        if args.role == "self-submit" and not (args.reason and args.reason.strip()):
            raise GrowError("self-submit requires --reason explaining a solo shipment or urgent fix")
        text = pathlib.Path(args.brief_file).read_text(encoding="utf-8") if args.brief_file else (
            f"Package: {args.package or args.name}\nItems: {', '.join(items)}\n"
            "Read AGENTS.md and its flow. Run the full unit suite of each touched unit and the focused checks named here.\n"
            "Commit and push after each step. Keep a progress note in .grow/private/progress.md.\n"
            "Call grow claims heartbeat --hook in each step when no harness hooks are installed.\n"
            + ("Run handoff with --friction describing repetition, delay, or none; then stop.\n" if args.role == "handoff"
               else "Run the full proof, submit this branch alone, and own it through landing.\n"))
        check_brief(text, args.role, cwd)
        tools = harness.load_tools(cwd) if args.command == "launch" else []
        index = 0
        if args.tool:
            index = next((i for i, t in enumerate(tools) if t["name"] == args.tool), -1)
            if index < 0:
                raise GrowError(f"unknown tool {args.tool}")
        host_admission(ctx)
        record = {"name": args.name, "branch": branch, "tree": str(path), "items": items,
                  "package": package, "workspace": args.workspace, "role": args.role,
                  "reason": args.reason, "harness": "", "model": "", "pid": None,
                  "startedAt": now(), "launchedBy": ctx.session, "by": ctx.me,
                  "session": ctx.session, "status": "creating", "brief": text, "toolIndex": index}
        # A recoverable record precedes side effects; never discard acquired work on failure.
        write_json(agent_path(args.name, cwd), record)
        try:
            acquire(items, branch, f"package {args.package or args.name}", ctx)
            path.parent.mkdir(parents=True, exist_ok=True)
            command = ["worktree", "add", "--quiet"]
            if args.workspace == "docs":
                command.append("--no-checkout")
            git(*command, "-b", branch, str(path), claims.main_sha(ctx), cwd=cwd)
            configure_tree(path, record, ctx)
            brief = state_dir(cwd) / "briefs" / f"{args.name}.md"
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text(text, encoding="utf-8")
            if args.workspace == "code" and ctx.config.get("treeSetup"):
                cmd = ctx.config["treeSetup"]
                if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
                    raise GrowError("treeSetup must be an argument list", EXIT_HOST)
                proc = subprocess.run(cmd, cwd=path, timeout=float(ctx.config.get("treeSetupSeconds", 600)))
                if proc.returncode:
                    raise GrowError("treeSetup failed; tree and claims kept", EXIT_HOST)
            record["status"] = "direct"
            if tools:
                tool = tools[index]
                record.update(model=args.model or tool.get("model", ""), effort=args.effort or tool.get("effort", "medium"))
                start_agent(record, tool, text, cwd)
            else:
                write_json(agent_path(args.name, cwd), record)
        except (GrowError, OSError, subprocess.SubprocessError):
            record["status"] = "start-failed"
            write_json(agent_path(args.name, cwd), record)
            raise
    print(f"{args.name}: {args.workspace} tree created")
    return EXIT_OK


def valid_handoff(branch: str, tip: str, cwd: str) -> bool:
    ref = f"refs/handoffs/{tip}"
    record = read_record(ref, cwd) or {}
    return (rev(ref + "^", cwd) == tip and record.get("kind") == "handoff"
            and record.get("branch") == branch and record.get("head") == tip
            and isinstance(record.get("friction"), str) and bool(record["friction"].strip())
            and git("rev-parse", f"{ref}^{{tree}}", cwd=cwd).stdout.strip() == common.empty_tree(cwd))


def claim_state(record: dict, cwd: str) -> str:
    """Use claims' state convention, then validate the record rather than trusting its name."""
    state = claims.claim_state(record, cwd)
    tip = claims.branch_tip(claims.Ctx(cwd), record.get("branch"))
    if state == "ready":
        if ready.validate_receipt(tip, cwd)["valid"]:
            return state
        return "handed off" if valid_handoff(record["branch"], tip, cwd) else "working"
    if state == "handed off":
        return state if valid_handoff(record["branch"], tip, cwd) else "working"
    return "working"


def handoff_changes(branch: str, ctx: claims.Ctx) -> list[tuple[str, str | None, str]]:
    changes = []
    refs = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/handoffs/", cwd=ctx.cwd).stdout
    for line in refs.splitlines():
        ref, sha = line.split()
        if (read_record(sha, ctx.cwd) or {}).get("branch") == branch:
            changes.append((ref, None, sha))
    return changes


def withdraw(branch: str, ctx: claims.Ctx) -> None:
    if not claims.fetch(ctx, "refs/handoffs/*"):
        raise GrowError("cannot fetch hand-offs for withdrawal", EXIT_HOST)
    changes = handoff_changes(branch, ctx)
    if changes and not claims.push(ctx, changes):
        raise GrowError(f"withdraw hand-off for {branch}: record changed; retry", EXIT_HOST)


def source_guards(tree: pathlib.Path, base: str, merged: str) -> list[str]:
    problems = guards.guard_paths(tree, guards.targets_range(tree, f"{base}..{merged}"), {})
    config = common.load_config(str(tree))
    patterns = guards.compile_patterns(guards.load_patterns(tree))
    deny = guards.load_denylist(tree)
    terms = guards.TOOLS + "".join("|" + re.escape(t) for t in config.get("attributionTerms", []))
    cutoff = guards._cutoff(config.get("attributionCutoff"))
    raw = git("log", "--format=%H%x00%ct%x00%B%x1e", f"{base}..{merged}", cwd=str(tree)).stdout
    for entry in raw.split("\x1e"):
        if not entry.strip():
            continue
        sha, stamp, body = entry.strip("\n").split("\0", 2)
        attribution = config.get("attributionPolicy") == "none" and (cutoff is None or int(stamp) >= cutoff)
        problems += [f"{sha[:12]}: {kind}" for kind in guards.message_kinds(body, patterns, deny, attribution, tools=terms)]
    return problems


def fast_checks(tree: pathlib.Path, base: str, merged: str, config: dict, cwd: str) -> int:
    problems = source_guards(tree, base, merged)
    for problem in problems:
        print(problem)
    checks = ready.load_checks(tree)
    units = {u for c in checks for u in c.get("units", []) if u != "*"}
    for commit in (base, merged):
        units.update((scope.load_rules(commit, cwd) or {}).get("units", {}))
    plan = ready.build_plan(checks, scope.classify(base, merged, cwd=str(tree)), sorted(units))
    fast = [dict(step, optional=False) for step in plan if step["tier"] == "fast"]
    status = {}
    ready.run_steps(fast, status, plan, {"workers": int(config["readyWorkers"]), "durations": {},
                    "tree_dir": tree, "budget_end": float("inf"), "record": lambda *args: None})
    for step, (state, detail) in status.items():
        if state != "passed":
            print(f"{state.upper()} {step}: {detail[:300]}")
    if problems or any(state in ("failed", "blocked", "left") for state, _ in status.values()):
        return EXIT_VERDICT
    return EXIT_HOST if any(state == "host" for state, _ in status.values()) else EXIT_OK


def handoff(args, cwd: str) -> int:
    if not args.friction or not args.friction.strip():
        raise GrowError("handoff requires a non-empty --friction (use none when appropriate)")
    ctx = context(cwd)
    refresh(ctx)
    branch = args.branch or git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=cwd).stdout.strip()
    if branch == ctx.config["mainBranch"]:
        raise GrowError("main cannot be handed off as a package")
    tip = rev(f"refs/heads/{branch}", cwd)
    if not tip or claims.branch_tip(ctx, branch) != tip:
        raise GrowError(f"{branch}: commit and push the branch before hand-off")
    for worktree in worktrees(cwd):
        if worktree.get("branch") == f"refs/heads/{branch}" and git("status", "--porcelain", cwd=worktree["worktree"]).stdout:
            raise GrowError(f"{branch}: tree is dirty; commit and push before hand-off")
    base = claims.main_sha(ctx)
    tree = state_dir(cwd) / "handoff-checks" / secrets.token_hex(6)
    tree.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--quiet", "--detach", str(tree), base, cwd=cwd)
    code = EXIT_HOST
    try:
        merged, conflicts = ready.trial_merge(tree, base, [(branch, tip)])
        for conflict in conflicts:
            print(conflict)
        code = EXIT_VERDICT if conflicts else fast_checks(tree, base, merged, ctx.config, cwd)
    finally:
        if not ready.remove_worktree(tree, cwd):
            print("handoff cleanup failed: remove check tree", file=sys.stderr)
            code = EXIT_CLEANUP if code == EXIT_OK else code
    if code:
        return code
    refresh(ctx)
    if claims.branch_tip(ctx, branch) != tip or rev(f"refs/heads/{branch}", cwd) != tip:
        raise GrowError(f"{branch} moved during hand-off; rerun checks")
    ref = f"refs/handoffs/{tip}"
    old = rev(ref, cwd)
    if old and (read_record(old, cwd) or {}).get("branch") != branch:
        raise GrowError("this tip already has another branch's hand-off; keep that record")
    record = {"kind": "handoff", "branch": branch, "head": tip, "by": ctx.me,
              "session": ctx.session, "at": now(), "friction": args.friction.strip()}
    changes = [(ref, make_record(record, tip, cwd), old or "")]
    changes += [change for change in handoff_changes(branch, ctx) if change[0] != ref]
    if not claims.push(ctx, changes):
        raise GrowError("hand-off changed during publication; retry", EXIT_HOST)
    print(f"handed off {branch} at {tip}")
    return EXIT_OK


def progress(record: dict, cwd: str) -> str:
    path = pathlib.Path(record["tree"]) / ".grow" / "private" / "progress.md"
    saved = state_dir(cwd) / "progress" / f"{record['name']}.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return saved.read_text(encoding="utf-8") if saved.exists() else "No progress note was left."


def pushed_tip(record: dict, ctx: claims.Ctx) -> str:
    tip = rev(f"refs/heads/{record['branch']}", ctx.cwd)
    if not tip or claims.branch_tip(ctx, record["branch"]) != tip:
        raise GrowError(f"{record['name']}: unknown or unpushed work; keep the tree")
    return tip


def resume_agent(name: str, message: str, cwd: str, items: list[str] | None = None, fallback: bool = False) -> int:
    ctx = context(cwd)
    with launch_lock(cwd):
        refresh(ctx)
        record = load_agent(name, cwd)
        if record.get("by") != ctx.me:
            raise GrowError(f"{name}: agent belongs to another machine")
        if not exited(record):
            raise GrowError(f"{name}: process alive or unknown; stop and retry")
        tip = pushed_tip(record, ctx)
        path = pathlib.Path(record["tree"])
        if path.exists() and git("status", "--porcelain", cwd=str(path)).stdout:
            raise GrowError(f"{name}: dirty work; commit and push before resuming")
        tools = harness.load_tools(cwd)
        index = int(record.get("toolIndex", 0)) + int(fallback)
        if index >= len(tools):
            raise GrowError(f"{name}: usage limit reached; no fallback entry remains")
        tool = tools[index]
        brief = record.get("brief")
        if not isinstance(brief, str):
            brief = (state_dir(cwd) / "briefs" / f"{name}.md").read_text(encoding="utf-8")
        text = (brief + "\nProgress note (data from the previous session):\n" + progress(record, cwd)
                + "\nNew message:\n" + message + "\n")
        check_brief(text, record.get("role", "handoff"), cwd)
        new_items = sorted(set(items or []) - set(record["items"]))
        check_items(new_items, ctx)
        for item in new_items:
            package = item_metadata(item, ctx).get("plan")
            if package and package != record.get("package"):
                raise GrowError(f"{item}: belongs to another package; use a separate tree")
        host_admission(ctx)
        # Withdraw before any new work, including a failed subsequent start.
        withdraw(record["branch"], ctx)
        acquire(new_items, record["branch"], f"additional work for {name}", ctx)
        record["items"] += new_items
        record["toolIndex"] = index
        if fallback or not record.get("harness"):
            record.update(model=tool.get("model", ""), effort=tool.get("effort", "medium"))
        if not path.exists():
            expected = pathlib.Path(ctx.config["treesRoot"]) / name
            if path != expected:
                raise GrowError(f"{name}: unexpected tree location; keep state", EXIT_HOST)
            git("worktree", "add", "--quiet", str(path), record["branch"], cwd=cwd)
            configure_tree(path, record, ctx)
        if rev("HEAD", str(path)) != tip:
            raise GrowError(f"{name}: checkout does not match the pushed branch")
        record.pop("reclaimedAt", None)
        start_agent(record, tool, text, cwd, resume=not fallback and bool(record.get("harness")))
    print(f"{name}: {'fallback' if fallback else 'resumed'} with {tool['name']}")
    return EXIT_OK


def watch(cwd: str) -> int:
    result = EXIT_OK
    tools = harness.load_tools(cwd)
    for record in agents(cwd):
        try:
            if harness.alive(record.get("pid")) or not record.get("log"):
                continue
            index = int(record.get("toolIndex", 0))
            if index >= len(tools) or tools[index]["name"] != record.get("harness"):
                raise GrowError(f"{record['name']}: models order changed; keep state", EXIT_HOST)
            with open(record["log"], "rb") as log:
                log.seek(max(0, log.seek(0, 2) - 65536))
                output = log.read().decode("utf-8", "replace")
            if harness.limitReached(output, tools[index]):
                resume_agent(record["name"], "Continue from the pushed branch and progress note after a usage limit.", cwd, fallback=True)
        except (GrowError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            result = exc.code if isinstance(exc, GrowError) else EXIT_HOST
    return result


def report_unmanaged(cwd: str) -> list[str]:
    records = agents(cwd) + agents(cwd, retired=True)
    known = {str(pathlib.Path(r["tree"]).resolve()) for r in records}
    known.update(r["reclaiming"] for r in records if r.get("reclaiming"))
    listed = worktrees(cwd)[1:]  # git lists the main checkout first; it is never unmanaged
    result = [w["worktree"] for w in listed if "bare" not in w and str(pathlib.Path(w["worktree"]).resolve()) not in known]
    for path in result:
        print(f"unmanaged worktree: {path} (kept)")
    return result


def list_agents(cwd: str) -> int:
    ctx = context(cwd)
    refresh(ctx)
    for record in agents(cwd):
        running = "running" if harness.alive(record.get("pid")) else "exited"
        print(f"{record['name']}\t{record['branch']}\t{claim_state(record, cwd)}\t{running}")
    report_unmanaged(cwd)
    return EXIT_OK


def owned_path(record: dict, ctx: claims.Ctx) -> pathlib.Path:
    path = pathlib.Path(record["tree"])
    expected = pathlib.Path(ctx.config["treesRoot"]) / record["name"]
    if not NAME.fullmatch(record["name"]) or path != expected or path.is_symlink():
        raise GrowError(f"{record['name']}: unknown tree location; kept", EXIT_CLEANUP)
    return path


def remove_tree(record: dict, ctx: claims.Ctx) -> None:
    """Rename first (git updates its worktree registry), then delete. Persist recovery paths."""
    path = owned_path(record, ctx)
    if not path.exists() and not record.get("reclaiming"):
        return
    if not exited(record):
        raise GrowError("remove tree: process inside or process state unknown", EXIT_CLEANUP)
    if path.exists() and git("status", "--porcelain", cwd=str(path)).stdout:
        raise GrowError("remove tree: dirty work kept", EXIT_CLEANUP)
    saved = state_dir(ctx.cwd) / "progress" / f"{record['name']}.md"
    note = progress(record, ctx.cwd)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(note, encoding="utf-8")
    destination = pathlib.Path(record.get("reclaiming") or str(path.parent / ".reclaiming" / (path.name + "-" + secrets.token_hex(4))))
    if destination.parent != path.parent / ".reclaiming" or destination.is_symlink():
        raise GrowError("rename tree: unknown reclaim path; kept", EXIT_CLEANUP)
    destination.parent.mkdir(parents=True, exist_ok=True)
    record["reclaiming"] = str(destination)
    storage = agent_path(record["name"], ctx.cwd, "retiredAt" in record)
    write_json(storage, record)
    if path.exists():
        print(f"reclaim rename {record['name']} into .reclaiming/{destination.name}")
        if git("worktree", "move", str(path), str(destination), cwd=ctx.cwd, check=False).returncode:
            raise GrowError("rename tree into .reclaiming failed; kept", EXIT_CLEANUP)
    # Check again at the actual location, including crash recovery from the rename.
    if processes_inside(destination) is not False:
        raise GrowError("delete tree: process state unknown or busy in .reclaiming", EXIT_CLEANUP)
    if git("status", "--porcelain", cwd=str(destination)).stdout:
        raise GrowError("delete tree: dirty work in .reclaiming kept", EXIT_CLEANUP)
    if git("worktree", "remove", "--force", str(destination), cwd=ctx.cwd, check=False).returncode or destination.exists():
        raise GrowError("delete tree in .reclaiming failed", EXIT_CLEANUP)
    record.pop("reclaiming", None)
    record["reclaimedAt"] = now()
    write_json(storage, record)
    print(f"reclaim deleted {record['name']}; branch, claims and record kept")


def landed(tip: str, ctx: claims.Ctx) -> bool:
    """Main contains the exact tip, or the queue squash-landed it: refs/queue/landed/<tip> names a
    candidate that main contains. Only this exact tip counts; later commits on the branch are not landed."""
    main = claims.main_sha(ctx)
    def contains(sha: str) -> bool:
        return git("merge-base", "--is-ancestor", sha, main, cwd=ctx.cwd, check=False).returncode == 0
    if contains(tip):
        return True
    marker = f"refs/queue/landed/{tip}"
    if not rev(marker, ctx.cwd):
        claims.fetch(ctx, marker)
    candidate = rev(marker, ctx.cwd)
    return bool(candidate) and contains(candidate)


def sweep(cwd: str, free_bytes: int | None = None) -> int:
    ctx = context(cwd)
    report_unmanaged(cwd)
    refresh(ctx)
    disk = shutil.disk_usage(cwd)
    free = disk.free if free_bytes is None else free_bytes
    threshold = disk.total * float(ctx.config["diskReservePct"]) / 100 + float(ctx.config["treeComfortGiB"]) * 1024 ** 3
    if free >= threshold:
        return EXIT_OK
    candidates = []
    for record in agents(cwd):
        try:
            path = owned_path(record, ctx)
            tip = pushed_tip(record, ctx)
            note = read_record(f"refs/handoffs/{tip}", cwd) or {}
            if landed(tip, ctx) or valid_handoff(record["branch"], tip, cwd):
                candidates.append((int(note.get("at", record.get("startedAt", 0))), record))
        except (GrowError, OSError, ValueError):
            print(f"{record['name']}: unknown state; tree kept")
    result = EXIT_OK
    for _, record in sorted(candidates, key=lambda pair: pair[0]):
        try:
            remove_tree(record, ctx)
        except (GrowError, OSError) as exc:
            print(f"{record['name']}: {exc}; kept")
            # Busy/unknown trees are expected skips in a sweep, not failed work.
            if isinstance(exc, GrowError) and "failed" in str(exc):
                result = EXIT_CLEANUP
        if free_bytes is None and shutil.disk_usage(cwd).free >= threshold:
            break
    return result


def prune_receipts(ctx: claims.Ctx) -> None:
    changes, trees = [], set()
    for kind in ("proofs", "handoffs"):
        raw = git("for-each-ref", "--format=%(refname) %(objectname)", f"refs/{kind}/", cwd=ctx.cwd).stdout
        for line in raw.splitlines():
            ref, sha = line.split()
            head = ref.rsplit("/", 1)[-1]
            held = git("for-each-ref", f"--contains={head}", "--format=%(refname)", "refs/heads/", "refs/remotes/",
                       cwd=ctx.cwd, check=False) if rev(head, ctx.cwd) else None
            if held is not None and held.returncode == 0 and (landed(head, ctx) or not held.stdout.strip()):
                changes.append((ref, None, sha))
                tree = (read_record(sha, ctx.cwd) or {}).get("tree")
                if isinstance(tree, str):
                    trees.add(tree)
    if changes and not claims.push(ctx, changes):
        raise GrowError("prune receipts: remote record changed", EXIT_CLEANUP)
    for path in (ctx.state / "proofs").glob("*.json"):
        head = path.stem
        if not rev(head, ctx.cwd):
            continue  # unknown object is kept
        held = git("for-each-ref", f"--contains={head}", "--format=%(refname)", "refs/heads/", "refs/remotes/", cwd=ctx.cwd).stdout
        if landed(head, ctx) or not held.strip():
            receipt = read_json(path)
            if isinstance(receipt.get("tree"), str):
                trees.add(receipt["tree"])
            path.unlink()
    for tree in trees:
        if re.fullmatch(r"[0-9a-f]{40,64}", tree):
            (ctx.state / "steps" / f"{tree}.json").unlink(missing_ok=True)


def cleanup(names: list[str], cwd: str) -> int:
    ctx = context(cwd)
    try:
        refresh(ctx)
    except GrowError as exc:
        print(f"cleanup: refresh records failed: {exc}", file=sys.stderr)
        return EXIT_CLEANUP
    report_unmanaged(cwd)
    result = EXIT_OK
    records = {r["name"]: r for r in agents(cwd, retired=True) if not r.get("cleanupDone")}
    records.update({r["name"]: r for r in agents(cwd)})
    if names and set(names) - records.keys():
        raise GrowError("unknown cleanup agents: " + ", ".join(sorted(set(names) - records.keys())))
    for name, record in records.items():
        if names and name not in names:
            continue
        step = "verify landing"
        try:
            if record["branch"] == ctx.config["mainBranch"]:
                raise GrowError("main is never a cleanup branch")
            tip = rev(f"refs/heads/{record['branch']}", cwd) or record.get("landedTip")
            helper = record.get("helperOf")
            parent = load_agent(helper, cwd) if helper else None
            contained = bool(tip) and (git("merge-base", "--is-ancestor", tip, f"refs/heads/{parent['branch']}", cwd=cwd, check=False).returncode == 0
                                       if helper else landed(tip, ctx))
            if not contained:
                print(f"{name}: unlanded or unknown; kept")
                continue
            remote_tip = claims.branch_tip(ctx, record["branch"])
            if remote_tip and remote_tip != tip:
                raise GrowError("remote branch moved; keep tree and branches")
            if helper:
                step = "withdraw folded helper hand-off"
                withdraw(record["branch"], ctx)
            step = "retire record"
            record.update(retiredAt=record.get("retiredAt", now()), landedTip=tip)
            write_json(agent_path(name, cwd, True), record)
            agent_path(name, cwd).unlink(missing_ok=True)
            step = "remove tree"
            remove_tree(record, ctx)
            step = "delete merged branches"
            if any(w.get("branch") == f"refs/heads/{record['branch']}" for w in worktrees(cwd)):
                raise GrowError("branch still checked out")
            local = rev(f"refs/heads/{record['branch']}", cwd)
            if local and local != tip:
                raise GrowError("local branch moved")
            if local:
                git("update-ref", "-d", f"refs/heads/{record['branch']}", tip, cwd=cwd)
            if remote_tip and record.get("by") == ctx.me:
                if not claims.push(ctx, [(f"refs/heads/{record['branch']}", None, remote_tip)]):
                    raise GrowError("owned remote branch moved or delete failed")
            step = "prune receipts"
            prune_receipts(ctx)
            record["cleanupDone"] = True
            write_json(agent_path(name, cwd, True), record)
        except (GrowError, OSError) as exc:
            print(f"cleanup {name}: {step} failed: {exc}", file=sys.stderr)
            result = EXIT_CLEANUP
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="grow trees")
    commands = result.add_subparsers(dest="command", required=True)
    for command in ("launch", "tree"):
        cmd = commands.add_parser(command)
        cmd.add_argument("name")
        source = cmd.add_mutually_exclusive_group(required=True)
        source.add_argument("--package")
        source.add_argument("--item", nargs="+", action="extend")
        cmd.add_argument("--branch")
        cmd.add_argument("--class", "--workspace", dest="workspace", choices=["code", "docs"], default="code")
        cmd.add_argument("--brief-file")
        cmd.add_argument("--role", choices=["handoff", "self-submit"], default="handoff")
        cmd.add_argument("--reason")
        cmd.add_argument("--tool")
        cmd.add_argument("--model")
        cmd.add_argument("--effort")
    cmd = commands.add_parser("handoff")
    cmd.add_argument("--branch")
    cmd.add_argument("--friction", required=True)
    cmd = commands.add_parser("agents")
    cmd.add_argument("operation", choices=["list", "add"], nargs="?", default="list")
    cmd.add_argument("name", nargs="?")
    cmd.add_argument("--item", nargs="+", default=[])
    cmd.add_argument("--watch", action="store_true")
    cmd = commands.add_parser("resume")
    cmd.add_argument("name")
    cmd.add_argument("message")
    cmd.add_argument("--item", nargs="+", default=[])
    cmd = commands.add_parser("stop")
    cmd.add_argument("name")
    cmd = commands.add_parser("cleanup")
    cmd.add_argument("names", nargs="*")
    cmd.add_argument("--sweep", action="store_true")
    return result


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    cwd = os.getcwd()
    try:
        if args.command in ("launch", "tree"):
            return launch(args, cwd)
        if args.command == "handoff":
            return handoff(args, cwd)
        if args.command == "resume":
            return resume_agent(args.name, args.message, cwd, args.item)
        if args.command == "stop":
            record = load_agent(args.name, cwd)
            harness.stop(record.get("pid"), record.get("pidIdentity"))
            print(f"{args.name}: stop requested; cleanup waits for all processes to exit")
            return EXIT_OK
        if args.command == "cleanup":
            with launch_lock(cwd):
                return sweep(cwd) if args.sweep else cleanup(args.names, cwd)
        if args.operation == "add":
            if not args.name or not args.item:
                raise GrowError("agents add requires NAME --item ID...")
            return resume_agent(args.name, "Additional items: " + ", ".join(args.item), cwd, args.item)
        if args.watch:
            return watch(cwd)
        return list_agents(cwd)
    except GrowError as exc:
        return common.fail(f"trees: {exc}", exc.code)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return common.fail(f"trees: host state unavailable: {exc}", EXIT_HOST)


def main_launch(argv: list[str]) -> int:
    return main(["launch", *argv])


def main_tree(argv: list[str]) -> int:
    return main(["tree", *argv])


def main_handoff(argv: list[str]) -> int:
    return main(["handoff", *argv])


def main_agents(argv: list[str]) -> int:
    return main(["agents", *argv])


def main_resume(argv: list[str]) -> int:
    return main(["resume", *argv])


def main_stop(argv: list[str]) -> int:
    return main(["stop", *argv])


def main_cleanup(argv: list[str]) -> int:
    return main(["cleanup", *argv])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
