"""ready [--base REF] [--bundle B1 B2 ...] [--list] [--no-push] -- prove a branch or bundle (spec/05-ready.md).

Steps: fetch the base; trial-merge the inputs in order onto it in a temporary detached worktree;
scan conflicts (base: fail, in-flight claimed branches: report); plan from scope + .grow/checks.json;
run the fast tier in parallel, then the server tier (presubmitCommand or locally); write step
receipts and, on a pass, the proof receipt (local + refs/proofs/<head>).

Inputs: without --bundle the input is this checkout's HEAD. With --bundle each name resolves to the
pushed branch on the remote, else a local ref. The receipt's `head` is the trial-merge result: the
tip itself when it already contains the base, otherwise a deterministic merge commit (fixed author,
committer and dates), so the same inputs always give the same head. `inputs` lists the input tips.

Checks (.grow/checks.json, read from the merged tree): id, cmd (argument list), tier fast|server,
units (default ["*"]), per "unit" ({unit} substituted), needs, always, optional, docs.

Exit-code convention for checks: 0 pass, 2 host problem (no verdict, e.g. disk full), anything else a
verdict. A command that cannot start (not found, OSError) is also a host problem. ready exits 2 when
the only failures are host problems, 1 on any verdict failure or conflict, 4 when it passed but the
temporary worktree could not be removed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from grow import scope as scope_mod
from grow.common import (EXIT_CLEANUP, EXIT_HOST, EXIT_OK, EXIT_VERDICT, GrowError, fail, fetch_refs, git,
                         load_config, machine_id, make_record, now, push_create, push_update,
                         read_record, rev, state_dir)

KIT_DIR = pathlib.Path(__file__).resolve().parent
IDENTITY = {"GIT_AUTHOR_NAME": "grow", "GIT_AUTHOR_EMAIL": "grow@example.invalid",
            "GIT_COMMITTER_NAME": "grow", "GIT_COMMITTER_EMAIL": "grow@example.invalid"}


# --- receipts ----------------------------------------------------------------

RUNNER_FILES = ("common.py", "ready.py", "scope.py")


def runner_digest(kit_dir: pathlib.Path | None = None) -> str:
    """sha256 over the names and bytes of the files that decide a verdict.

    Only the runner itself counts, so a change to claims or bootstrap does not invalidate proofs.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in (kit_dir or KIT_DIR).glob("*.py") if p.name in RUNNER_FILES):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def toolchain_at(commit: str, cwd: str) -> dict:
    """Run the `toolchain` commands named in .grow/config.json at COMMIT; first output line each."""
    proc = git("show", f"{commit}:.grow/config.json", cwd=cwd, check=False)
    try:
        commands = json.loads(proc.stdout).get("toolchain", {}) if proc.returncode == 0 else {}
    except (json.JSONDecodeError, AttributeError):
        raise GrowError(f"{commit[:12]}: .grow/config.json is not valid JSON")
    result = {}
    for name, cmd in sorted(commands.items()):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GrowError(f"toolchain {name}: {exc}"[:300], EXIT_HOST)
        if out.returncode:
            raise GrowError(f"toolchain {name}: exit {out.returncode}", EXIT_HOST)
        result[name] = first_line(out.stdout) or first_line(out.stderr)
    return result


def steps_dir(cwd: str) -> pathlib.Path:
    path = state_dir(cwd) / "steps"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_json(path: pathlib.Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_json(path: pathlib.Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def known_durations(cwd: str) -> dict[str, float]:
    """Latest recorded seconds per step id, across all step receipts."""
    latest: dict[str, tuple[int, float]] = {}
    for path in steps_dir(cwd).glob("*.json"):
        for sid, entry in load_json(path).items():
            if isinstance(entry, dict) and "seconds" in entry and entry.get("at", 0) >= latest.get(sid, (-1, 0))[0]:
                latest[sid] = (entry.get("at", 0), float(entry["seconds"]))
    return {sid: secs for sid, (_, secs) in latest.items()}


# --- plan --------------------------------------------------------------------

def load_checks(tree_dir: pathlib.Path) -> list[dict]:
    path = tree_dir / ".grow" / "checks.json"
    if not path.exists():
        return []
    try:
        checks = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise GrowError(f".grow/checks.json: {exc}")
    ids = set()
    for check in checks:
        cmd = check.get("cmd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
            raise GrowError(f"check {check.get('id')}: cmd must be a non-empty argument list")
        if check.get("tier", "fast") not in ("fast", "server") or check.get("id") in ids:
            raise GrowError(f"check {check.get('id')}: bad tier or duplicate id")
        ids.add(check["id"])
    for check in checks:
        unknown = set(check.get("needs", [])) - ids
        if unknown:
            raise GrowError(f"check {check['id']} needs unknown check(s) {sorted(unknown)}")
    return checks


def build_plan(checks: list[dict], result: dict, all_units: list[str]) -> list[dict]:
    """Steps for a scope result: docs-only -> docs checks; packages -> intersecting + always; else all."""
    kind = result["scope"]
    changed = set(kind.split(":", 1)[1].split(",")) if kind.startswith("packages:") else set()
    by_id = {c["id"]: c for c in checks}

    def selected(check: dict) -> bool:
        units = check.get("units", ["*"])
        if kind == "docs-only":
            return bool(check.get("docs"))
        if changed:
            return bool(check.get("always")) or "*" in units or bool(changed & set(units))
        return True

    chosen = [c["id"] for c in checks if selected(c)]
    for cid in chosen:  # needs join the plan (fail closed), transitively
        chosen += [n for n in by_id[cid].get("needs", []) if n not in chosen]
    plan = []
    for check in checks:
        if check["id"] not in chosen:
            continue
        base = {"check": check["id"], "tier": check.get("tier", "fast"), "needs": check.get("needs", []),
                "optional": bool(check.get("optional"))}
        if check.get("per") != "unit":
            plan.append(dict(base, id=check["id"], cmd=list(check["cmd"])))
            continue
        units = check.get("units", ["*"])
        pool = all_units if "*" in units else [u for u in units if u != "*"]
        targets = [u for u in pool if u in changed] or pool
        if not targets:
            raise GrowError(f"check {check['id']} is per unit but no units are defined")
        for unit in targets:
            plan.append(dict(base, id=f"{check['id']}:{unit}", cmd=[a.replace("{unit}", unit) for a in check["cmd"]]))
    return plan


# --- running -----------------------------------------------------------------

def first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:300]


def run_step(step: dict, cwd: pathlib.Path) -> tuple[int, str, float]:
    start = time.time()
    try:
        proc = subprocess.run(step["cmd"], cwd=cwd, capture_output=True, text=True)
    except OSError as exc:  # not found, no disk, no permission: a host problem
        return EXIT_HOST, f"cannot run {step['cmd'][0]}: {exc}"[:300], time.time() - start
    line = first_line(proc.stderr) or first_line(proc.stdout) or f"exit {proc.returncode}"
    if proc.returncode:
        step["_output"] = (proc.stdout or "") + (proc.stderr or "")  # kept for the private failure log
    return proc.returncode, line, time.time() - start


def run_steps(steps: list[dict], status: dict, plan: list[dict], ctx: dict) -> None:
    """Run steps with needs, shortest first, up to ctx['workers'] at once, reporting every failure.

    status maps step id -> (state, detail); states: passed, failed, host, blocked, left.
    """
    instances: dict[str, list[str]] = {}
    for step in plan:
        instances.setdefault(step["check"], []).append(step["id"])
    durations = ctx["durations"]
    order = {s["id"]: i for i, s in enumerate(plan)}
    pending = sorted((s for s in steps if s["id"] not in status),
                     key=lambda s: (0, durations[s["id"]], 0) if s["id"] in durations else (1, 0, order[s["id"]]))
    running = {}
    with ThreadPoolExecutor(max(1, ctx["workers"])) as pool:
        while pending or running:
            for step in list(pending):
                needed = [i for n in step["needs"] for i in instances.get(n, [])]
                states = [status.get(i, ("pending",))[0] for i in needed]
                bad = [i for i, st in zip(needed, states) if st in ("failed", "host", "blocked", "left")]
                if bad:
                    status[step["id"]] = ("blocked", f"needs {', '.join(bad)}")
                elif all(st == "passed" for st in states):
                    if step["optional"] and time.time() + durations.get(step["id"], 0) > ctx["budget_end"]:
                        status[step["id"]] = ("left", "optional budget spent")
                    elif len(running) < ctx["workers"]:
                        running[pool.submit(run_step, step, ctx["tree_dir"])] = step
                    else:
                        continue
                else:
                    continue
                pending.remove(step)
            if not running:
                for step in pending:
                    status[step["id"]] = ("blocked", "needs a check that cannot run in this tier")
                return
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                step = running.pop(future)
                code, line, seconds = future.result()
                state = "passed" if code == 0 else "host" if code == EXIT_HOST else "failed"
                status[step["id"]] = (state, line)
                ctx.setdefault("timings", []).append({"name": step["id"], "seconds": seconds, "tier": step["tier"]})
                print(f"{'PASS' if code == 0 else 'FAIL'} {step['id']} ({seconds:.1f}s)", flush=True)
                if state != "host":  # a host problem says nothing about the code: no step record
                    ctx["record"](step, state == "passed", seconds)


def run_presubmit(steps: list[dict], status: dict, ctx: dict) -> None:
    todo = [s for s in steps if s["id"] not in status]
    if not todo:
        return
    if any(state in ("failed", "host", "blocked") for state, _ in status.values()):
        for step in todo:
            status[step["id"]] = ("blocked", "presubmit not sent: fast tier failed")
        return
    cmd = [a.replace("{tree}", ctx["tree"]).replace("{head}", ctx["head"]) for a in ctx["presubmit"]]
    if cmd == ctx["presubmit"]:
        cmd.append(ctx["tree"])
    code, line, seconds = run_step({"cmd": cmd}, ctx["tree_dir"])
    state = "passed" if code == 0 else "host" if code == EXIT_HOST else "failed"
    print(f"{'PASS' if code == 0 else 'FAIL'} presubmit ({seconds:.1f}s): {', '.join(s['id'] for s in todo)}", flush=True)
    for step in todo:
        status[step["id"]] = (state, f"presubmit: {line}")
        if state != "host":
            ctx["record"](step, state == "passed", seconds)


# --- merging and conflicts -------------------------------------------------------

def merge_tree(ours: str, theirs: str, cwd: str) -> tuple[str | None, list[str]]:
    """(tree, conflicted files) of git's automatic merge; tree is None on conflict."""
    proc = git("merge-tree", "--write-tree", "--name-only", ours, theirs, cwd=cwd, check=False)
    lines = proc.stdout.split("\n")
    if proc.returncode == 0:
        return lines[0].strip(), []
    if proc.returncode == 1:
        files = []
        for line in lines[1:]:
            if not line.strip():
                break
            files.append(line.strip())
        return None, sorted(set(files))
    raise GrowError(f"git merge-tree failed: {proc.stderr.strip()[:300]}", EXIT_HOST)


def trial_merge(tree_dir: pathlib.Path, base: str, inputs: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """Merge inputs in order onto base in tree_dir. Returns (merged head, conflict messages)."""
    cwd = str(tree_dir)
    stamp = max(int(git("log", "-1", "--format=%ct", sha, cwd=cwd).stdout) for sha in [base] + [s for _, s in inputs])
    env = dict(os.environ, **IDENTITY, GIT_AUTHOR_DATE=f"{stamp} +0000", GIT_COMMITTER_DATE=f"{stamp} +0000")
    conflicts = []
    for name, sha in inputs:
        proc = subprocess.run(["git", "merge", "--no-edit", "-m", f"grow ready: merge {name}", sha],
                              cwd=cwd, env=env, capture_output=True, text=True)
        if proc.returncode == 0:
            continue
        files = git("diff", "--name-only", "--diff-filter=U", cwd=cwd).stdout.split()
        git("merge", "--abort", cwd=cwd, check=False)
        if not files:
            conflicts.append(f"CONFLICT {name}: merge failed: {first_line(proc.stderr or proc.stdout)}")
            continue
        alone, _ = merge_tree(base, sha, cwd)
        against = "earlier bundle inputs" if alone else "the base"
        conflicts.append(f"CONFLICT {name} with {against}: {', '.join(files)}")
    return rev("HEAD", cwd), conflicts


def inflight_notes(merged: str, base: str, inputs: list[str], config: dict, cwd: str) -> list[str]:
    """Report-only conflicts with branches named by live claims (refs/claims/<id>)."""
    if not fetch_refs("refs/claims/*", config["remote"], cwd, timeout=config["networkSeconds"]):
        return ["note: in-flight scan skipped, claims fetch failed"]
    refs = git("for-each-ref", "--format=%(refname)", "refs/claims/", cwd=cwd).stdout.split()
    notes, seen = [], set(inputs)
    for ref in refs:
        if ref.startswith(("refs/claims/session/", "refs/claims/queue/")):
            continue
        branch = (read_record(ref, cwd) or {}).get("branch")
        if not isinstance(branch, str) or branch in seen:
            continue
        seen.add(branch)
        sha = remote_branch(branch, config, cwd)
        if not sha or git("merge-base", "--is-ancestor", sha, base, cwd=cwd, check=False).returncode == 0:
            continue
        tree, files = merge_tree(merged, sha, cwd)
        if tree is None:
            notes.append(f"note: in-flight {branch} ({ref[len('refs/claims/'):]}) conflicts: {', '.join(files)}")
    return notes


def remote_branch(name: str, config: dict, cwd: str) -> str | None:
    remote = config["remote"]
    tracking = f"refs/remotes/{remote}/{name}"
    proc = git("fetch", "--quiet", remote, f"+refs/heads/{name}:{tracking}", cwd=cwd, check=False,
               timeout=config["networkSeconds"])
    return rev(tracking, cwd) if proc.returncode == 0 else None


def resolve_base(ref: str, config: dict, cwd: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", ref) and rev(ref, cwd):
        return ref
    name = ref.removeprefix(config["remote"] + "/")
    sha = remote_branch(name, config, cwd)
    if not sha:
        raise GrowError(f"cannot fetch base {name} from {config['remote']}", EXIT_HOST)
    return sha


# --- proof -------------------------------------------------------------------------

def publish(receipt: dict, config: dict, cwd: str) -> bool:
    ref = f"refs/proofs/{receipt['head']}"
    sha = make_record(receipt, receipt["head"], cwd)
    git("update-ref", ref, sha, cwd=cwd)
    out = git("ls-remote", config["remote"], ref, cwd=cwd, check=False, timeout=config["networkSeconds"])
    if out.returncode:
        return False
    old = out.stdout.split()[0] if out.stdout.strip() else None
    if old:
        return push_update(ref, sha, old, config["remote"], cwd, timeout=config["networkSeconds"])
    return push_create(ref, sha, config["remote"], cwd, timeout=config["networkSeconds"])


def load_receipt(head: str, config: dict, cwd: str) -> dict | None:
    local = state_dir(cwd) / "proofs" / f"{head}.json"
    if local.exists():
        return load_json(local)
    ref = f"refs/proofs/{head}"
    git("fetch", "--quiet", config["remote"], f"+{ref}:{ref}", cwd=cwd, check=False, timeout=config["networkSeconds"])
    if git("rev-parse", "--verify", "--quiet", f"{ref}^", cwd=cwd, check=False).stdout.strip() != head:
        return None
    return read_record(ref, cwd)


def validate_receipt(head: str, cwd: str | None = None, _depth: int = 0) -> dict:
    """{"valid": bool, "reason": str, "receipt": dict|None} for tip HEAD, with carry-forward."""
    cwd = cwd or os.getcwd()
    config = load_config(cwd)
    head = rev(head, cwd) or head
    receipt = load_receipt(head, config, cwd)
    reason = "no receipt"
    if receipt is not None:
        reason = check_receipt(receipt, head, cwd)
        if not reason:
            return {"valid": True, "reason": "", "receipt": receipt}
    carried = carry_forward(head, config, cwd, _depth) if _depth < 20 else None
    if carried:
        return {"valid": True, "reason": "", "receipt": carried}
    return {"valid": False, "reason": reason, "receipt": receipt}


def check_receipt(receipt: dict, head: str, cwd: str) -> str:
    if receipt.get("head") != head:
        return "head does not match the tip"
    if receipt.get("passed") is not True or not receipt.get("commands"):
        return "not passed or no commands"
    if receipt.get("runner") != runner_digest():
        return "runner changed"
    try:
        if receipt.get("toolchain") != toolchain_at(head, cwd):
            return "toolchain differs from the tip's pins"
    except GrowError as exc:
        return f"toolchain unavailable: {exc}"
    base = receipt.get("base") or ""
    if git("merge-base", "--is-ancestor", base, head, cwd=cwd, check=False).returncode:
        return "base is not an ancestor of the tip"
    return ""


def carry_forward(head: str, config: dict, cwd: str, depth: int) -> dict | None:
    """Y = merge of main into proved X keeps X's receipt (spec/05-ready.md#receipts)."""
    parents = git("rev-list", "--parents", "-n1", head, cwd=cwd).stdout.split()[1:]
    if len(parents) != 2:
        return None
    main_sha = remote_branch(config["mainBranch"], config, cwd) or rev(f"refs/remotes/{config['remote']}/{config['mainBranch']}", cwd)
    if not main_sha:
        return None
    head_tree = rev(f"{head}^{{tree}}", cwd) or git("rev-parse", f"{head}^{{tree}}", cwd=cwd).stdout.strip()
    for proved, merged_main in (parents, parents[::-1]):
        if git("merge-base", "--is-ancestor", merged_main, main_sha, cwd=cwd, check=False).returncode:
            continue
        auto, _ = merge_tree(proved, merged_main, cwd)
        if auto != head_tree:
            continue
        via_x, _ = merge_tree(main_sha, proved, cwd)
        via_y, _ = merge_tree(main_sha, head, cwd)
        if via_x is None or via_x != via_y:
            continue
        sub = validate_receipt(proved, cwd, depth + 1)
        if sub["valid"]:
            return dict(sub["receipt"], head=head, carriedFrom=proved)
    return None


# --- the command -------------------------------------------------------------------

def remove_worktree(path: pathlib.Path, cwd: str) -> bool:
    git("worktree", "remove", "--force", str(path), cwd=cwd, check=False)
    shutil.rmtree(path, ignore_errors=True)
    git("worktree", "prune", cwd=cwd, check=False)
    return not path.exists()


def ready(args: argparse.Namespace, cwd: str) -> int:
    config = load_config(cwd)
    started = time.time()
    base = resolve_base(args.base or config["mainBranch"], config, cwd)
    if args.bundle:
        inputs = []
        for name in args.bundle:
            sha = remote_branch(name, config, cwd) or rev(name, cwd)
            if not sha:
                raise GrowError(f"unknown input {name}")
            inputs.append((name, sha))
    else:
        name = git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd).stdout.strip()
        inputs = [(name, rev("HEAD", cwd))]
    tree_dir = state_dir(cwd) / "ready" / secrets.token_hex(6)
    tree_dir.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--quiet", "--detach", str(tree_dir), base, cwd=cwd)
    code = EXIT_HOST
    try:
        code = ready_in(tree_dir, base, inputs, args, config, cwd, started)
    finally:
        if not remove_worktree(tree_dir, cwd):
            print(f"cleanup: could not remove {tree_dir}", file=sys.stderr)
            code = EXIT_CLEANUP if code == EXIT_OK else code
    return code


def _record_metrics(cwd, merged: str, plan: list[dict], status: dict, ctx: dict) -> None:
    """Content-free run report plus private failure logs (part 11), when monitoring is present."""
    try:
        from . import monitor
    except ImportError:
        return
    failures = [{"phase": s["tier"], "command": s["id"], "exitCode": 1, "firstError": status[s["id"]][1],
                 "output": s.get("_output", "")} for s in plan if status[s["id"]][0] == "failed"]
    try:
        monitor.record_run(str(cwd), merged, ctx.get("timings", []), failures)
    except (OSError, ValueError, GrowError) as exc:  # metrics never change the verdict
        print(f"metrics not recorded: {exc}", file=sys.stderr)


def ready_in(tree_dir, base, inputs, args, config, cwd, started) -> int:
    merged, conflicts = trial_merge(tree_dir, base, inputs)
    for line in conflicts + inflight_notes(merged, base, [n for n, _ in inputs], config, cwd):
        print(line)
    if conflicts:
        return EXIT_VERDICT
    tree = git("rev-parse", f"{merged}^{{tree}}", cwd=cwd).stdout.strip()
    result = scope_mod.classify(base, merged, cwd=str(tree_dir))
    print(f"scope {result['scope']}: {result['reason']}")
    units = set()
    for commit in (base, merged):
        units |= set((scope_mod.load_rules(commit, cwd) or {}).get("units", {}))
    checks = load_checks(tree_dir)
    units |= {u for c in checks for u in c.get("units", []) if u != "*"}
    plan = build_plan(checks, result, sorted(units))

    runner, tools = runner_digest(), toolchain_at(merged, cwd)
    steps_path = steps_dir(cwd) / f"{tree}.json"
    recorded = load_json(steps_path)
    status = {s["id"]: ("passed", "passed on this tree") for s in plan
              if recorded.get(s["id"], {}).get("passed") is True
              and recorded[s["id"]].get("cmd") == s["cmd"] and recorded[s["id"]].get("runner") == runner
              and recorded[s["id"]].get("toolchain") == tools}
    if args.list:
        for step in plan:
            mark = "skip" if step["id"] in status else "run "
            print(f"{mark} {step['tier']:6} {step['id']}{' (optional)' if step['optional'] else ''}: {shlex.join(step['cmd'])}")
        return EXIT_OK
    if not plan:
        print("empty plan: nothing to prove, no receipt written")
        return EXIT_OK
    for sid in status:
        print(f"SKIP {sid} (passed on tree {tree[:12]})")

    def record(step: dict, passed: bool, seconds: float) -> None:
        recorded[step["id"]] = {"passed": passed, "seconds": round(seconds, 3), "cmd": step["cmd"],
                                "runner": runner, "toolchain": tools, "at": now()}
        write_json(steps_path, {**load_json(steps_path), step["id"]: recorded[step["id"]]})

    ctx = {"workers": int(config["readyWorkers"]), "durations": known_durations(cwd), "tree_dir": tree_dir,
           "budget_end": started + float(config["readyBudgetMinutes"]) * 60, "record": record,
           "tree": tree, "head": merged, "presubmit": config.get("presubmitCommand")}
    run_steps([s for s in plan if s["tier"] == "fast"], status, plan, ctx)
    server = [s for s in plan if s["tier"] == "server"]
    if ctx["presubmit"]:
        run_presubmit(server, status, ctx)
    else:
        run_steps(server, status, plan, ctx)

    by_state: dict[str, list[str]] = {}
    for step in plan:
        state, detail = status[step["id"]]
        by_state.setdefault(state, []).append(step["id"])
        label = {"failed": "FAIL", "host": "HOST", "blocked": "NOT RUN", "left": "LEFT"}.get(state)
        if label:
            print(f"{label} {step['id']}: {detail[:300]}")
    _record_metrics(cwd, merged, plan, status, ctx)
    if by_state.get("failed") or (by_state.get("blocked") and not by_state.get("host")):
        return EXIT_VERDICT
    if by_state.get("host"):
        return EXIT_HOST
    commands = by_state.get("passed", [])
    if not commands:
        print("nothing passed (all optional checks left): no receipt written")
        return EXIT_OK
    receipt = {"schema": 1, "head": merged, "base": base, "tree": tree, "commands": commands,
               "runner": runner, "toolchain": tools, "platform": platform.platform(), "passed": True,
               "left": by_state.get("left", []), "seconds": int(time.time() - started),
               "machine": machine_id(config), "at": now(), "inputs": [sha for _, sha in inputs]}
    write_json(state_dir(cwd) / "proofs" / f"{merged}.json", receipt)
    print(f"proof {merged}: {len(commands)} commands passed")
    if not args.no_push and not publish(receipt, config, cwd):
        print(f"proof written locally; publishing refs/proofs/{merged} failed", file=sys.stderr)
        return EXIT_HOST
    return EXIT_OK


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grow ready", description="Prove a branch or an ordered bundle.")
    parser.add_argument("--base", help="base branch on the remote (default: mainBranch) or a full SHA")
    parser.add_argument("--bundle", nargs="+", metavar="BRANCH", help="ordered inputs (default: this HEAD)")
    parser.add_argument("--list", action="store_true", help="print the plan and stop")
    parser.add_argument("--no-push", action="store_true", help="write the proof locally only")
    args = parser.parse_args(argv)
    try:
        return ready(args, os.getcwd())
    except GrowError as exc:
        return fail(f"ready: {exc}", exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
