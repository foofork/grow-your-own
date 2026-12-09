"""Prove ordered hand-offs once, submit their immutable tips, and follow landing.

The CLI runs in a separate process group and a checkout of the fetched main.
run() is the synchronous entry point for embedders; clocks below are injectable.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import io
import json
import os
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time

from . import claims, common, harness, queue, queue_client, queue_hosted, ready, trees
from .common import GrowError, git, load_config, make_record, read_record, rev, state_dir

DEFAULTS = {"afterPollSeconds": 60, "afterTimeoutMinutes": 240, "pollSeconds": 30,
            "queueWaitMinutes": 240, "benchmarkGlobs": ["benchmarks/**"], "aloneGlobs": {},
            "migrationsDir": "migrations"}


def settings(cwd: str) -> dict:
    config = {**DEFAULTS, **load_config(cwd)}
    for key, default in DEFAULTS.items():
        raw = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
        if raw is not None:
            if isinstance(default, dict):
                config[key] = json.loads(raw)
            elif isinstance(default, list):
                config[key] = [p.strip() for p in raw.split(",") if p.strip()]
            else:
                config[key] = raw if isinstance(default, str) else float(raw)
    if not isinstance(config["migrationsDir"], str) or not config["migrationsDir"]:
        raise GrowError("migrationsDir must be a nonempty path")
    config.setdefault("migrationGlobs", [config["migrationsDir"].rstrip("/") + "/**"])
    raw = os.environ.get("GROW_MIGRATION_GLOBS")
    if raw is not None:
        config["migrationGlobs"] = [p.strip() for p in raw.split(",") if p.strip()]
    for key in ("aloneKinds", "benchmarkGlobs", "migrationGlobs"):
        if not isinstance(config[key], list) or any(not isinstance(p, str) or not p for p in config[key]):
            raise GrowError(f"{key} must be a list of nonempty strings")
    for key in ("gatherCap", "afterPollSeconds", "afterTimeoutMinutes", "pollSeconds", "queueWaitMinutes"):
        if not isinstance(config[key], (int, float)) or config[key] <= 0:
            raise GrowError(f"{key} must be positive")
    if config.get("queueMode") != "hosted" and config["mainBranch"] != "main":
        raise GrowError("the self-hosted queue requires mainBranch main")
    return config


def server(config: dict, cwd: str) -> queue.Queue:
    repo = config.get("queueRepo")
    if not isinstance(repo, str) or not repo:
        raise GrowError("configure queueRepo")
    return queue.Queue(pathlib.Path(cwd) / repo)


def remote_status(config: dict, cwd: str, name: str | None = None):
    """Use the queue's read API. Never recover a watcher by submitting again."""
    if config.get("queueHost") == "local":
        q = server(config, cwd)
        return q.get(name) if name else q.records()
    host, repo = config.get("queueHost"), config.get("queueRepo")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host):
        raise GrowError("configure queueHost (or local)")
    if not isinstance(repo, str) or not repo or repo.startswith("-") or "\n" in repo:
        raise GrowError("configure queueRepo")
    argv = ["python3", "grow.py", "queue", "status", *([name] if name else []), "--repo", repo]
    try:
        proc = subprocess.run(["ssh", "--", host, *map(shlex.quote, argv)], cwd=cwd,
                              capture_output=True, text=True, timeout=config["networkSeconds"])
    except subprocess.TimeoutExpired as exc:
        raise GrowError("queue status timed out", 75) from exc
    except OSError as exc:
        raise GrowError("queue status unavailable", 2) from exc
    if proc.returncode:
        raise GrowError(proc.stderr.strip() or "queue status failed", proc.returncode if proc.returncode in (1, 2, 75) else 2)
    value = json.loads(proc.stdout)
    if not isinstance(value, dict if name else list):
        raise GrowError("invalid queue status", 2)
    return value


def hosted_status(name: str, cwd: str) -> dict | None:
    value = json.loads(queue_hosted.gh(["pr", "list", "--head", f"bundle/{name}", "--state", "all",
                                       "--json", "url,state"], cwd))
    if not isinstance(value, list) or len(value) > 1:
        raise GrowError("ambiguous hosted request", 2)
    if not value:
        return None
    pr = value[0]
    return {"name": name, "url": pr["url"], "state": {"MERGED": "landed", "CLOSED": "failed", "OPEN": "submitted"}[pr["state"]]}


def records(config: dict, cwd: str, name: str) -> list[dict]:
    if config.get("queueMode") == "hosted":
        record = hosted_status(name, cwd)
        return [record] if record else []
    return remote_status(config, cwd)


def refresh(ctx: claims.Ctx, main: bool = True) -> str:
    patterns = ["branches"] if main else []
    patterns += ["refs/claims/*", "refs/handoffs/*", "refs/proofs/*", "refs/queue/*", "refs/ship/failures/*"]
    if not claims.fetch(ctx, *patterns):
        raise GrowError("cannot fetch ship inputs", 2)
    return claims.main_sha(ctx)


def ancestor(a: str, b: str, cwd: str) -> bool:
    return git("merge-base", "--is-ancestor", a, b, cwd=cwd, check=False).returncode == 0


def changed(base: str, tip: str, cwd: str) -> list[str]:
    fork = git("merge-base", base, tip, cwd=cwd).stdout.strip()
    return git("diff", "--no-renames", "--name-only", "-z", fork, tip, cwd=cwd).stdout.strip("\0").split("\0")


def branch_claims(ctx: claims.Ctx) -> dict[str, list[tuple[str, str, dict]]]:
    grouped: dict[str, list] = {}
    for name, (sha, record) in claims.all_claims(ctx).items():
        branch = record.get("branch")
        if isinstance(branch, str) and branch:
            grouped.setdefault(branch, []).append((name, sha, record))
    return grouped


def dependencies(branch: str, grouped: dict) -> list[str]:
    ids = {name: b for b, entries in grouped.items() for name, _, _ in entries}
    return [ids.get(dep, dep) for _, _, record in grouped.get(branch, []) for dep in record.get("after", [])]


def landed_dependency(dep: str, ctx: claims.Ctx, base: str) -> bool:
    tip = claims.branch_tip(ctx, dep)
    if tip:
        return ancestor(tip, base, ctx.cwd) or bool(rev(f"refs/queue/landed/{tip}", ctx.cwd))
    return claims._dependency_landed(ctx, dep)


def evidence(branch: str, tip: str, ctx: claims.Ctx) -> bool:
    # Detect a rewritten hand-off even when there is also fresh evidence at Y.
    refs = git("for-each-ref", "--format=%(refname)", "refs/handoffs/", "refs/proofs/", cwd=ctx.cwd).stdout.splitlines()
    for ref in refs:
        record = read_record(ref, ctx.cwd) or {}
        old = record.get("head")
        if record.get("branch") == branch and isinstance(old, str) and rev(ref + "^", ctx.cwd) == old:
            if not ancestor(old, tip, ctx.cwd):
                raise GrowError(f"{branch}: pushed history was rewritten since its hand-off or proof")
    if trees.valid_handoff(branch, tip, ctx.cwd):
        return True
    ref = f"refs/proofs/{tip}"
    proof = read_record(ref, ctx.cwd)
    return bool(proof and rev(ref + "^", ctx.cwd) == tip
                and git("rev-parse", f"{ref}^{{tree}}", cwd=ctx.cwd).stdout.strip() == common.empty_tree(ctx.cwd)
                and not ready.check_receipt(proof, tip, ctx.cwd))


def gather(args, ctx: claims.Ctx, base: str) -> list[tuple[str, str]]:
    grouped = branch_claims(ctx)
    explicit = bool(args.branches or args.bundle)
    if args.branches and args.bundle:
        raise GrowError("use branches or --bundle, not both")
    if args.branches:
        names = args.branches
    elif args.bundle:
        members = [(record.get("position"), branch) for branch, entries in grouped.items()
                   for _, _, record in entries if record.get("bundle") == args.bundle]
        if any(not isinstance(pos, int) or pos < 1 for pos, _ in members):
            raise GrowError("bundle claims need positive positions")
        positions = {}
        for pos, branch in members:
            if pos in positions and positions[pos] != branch:
                raise GrowError("bundle claim positions must be unique")
            positions[pos] = branch
        names = list(dict.fromkeys(branch for _, branch in sorted(members)))
    else:
        owned = {branch for branch, entries in grouped.items() for _, _, record in entries
                 if record.get("orchestrator", record.get("by")) == ctx.me}
        for ref in git("for-each-ref", "--format=%(refname)", "refs/handoffs/", cwd=ctx.cwd).stdout.splitlines():
            record = read_record(ref, ctx.cwd) or {}
            if record.get("by") == ctx.me and isinstance(record.get("branch"), str):
                owned.add(record["branch"])
        names = []
        for branch in owned:
            tip = claims.branch_tip(ctx, branch)
            if tip and not ancestor(tip, base, ctx.cwd) and not rev(f"refs/queue/landed/{tip}", ctx.cwd) and evidence(branch, tip, ctx):
                names.append(branch)
        # Author timestamps order independent inputs; dependencies take precedence.
        names.sort(key=lambda b: (int(git("log", "-1", "--format=%at", claims.branch_tip(ctx, b), cwd=ctx.cwd).stdout), b))
    tips = {b: claims.branch_tip(ctx, b) for b in names}

    def needs(branch):
        declared = dependencies(branch, grouped)
        stacked = [b for b, tip in tips.items() if b != branch and tip and tips[branch]
                   and tip != tips[branch] and ancestor(tip, tips[branch], ctx.cwd)]
        return declared + stacked
    if len(names) != len(set(names)):
        raise GrowError("duplicate input branch")
    unknown = set(args.without) - set(names)
    if unknown:
        raise GrowError("--without names unknown inputs: " + ", ".join(sorted(unknown)))
    names = [name for name in names if name not in args.without]
    if not explicit:
        ordered = []
        pending = list(names)
        while pending:
            available = [b for b in pending if all(d in ordered or landed_dependency(d, ctx, base)
                         or args.after and d not in names for d in needs(b))]
            if not available:
                raise GrowError("input dependencies are missing or cyclic")
            branch = available[0]
            ordered.append(branch)
            pending.remove(branch)
        names = ordered[:int(ctx.config["gatherCap"])]
    inputs, earlier = [], set()
    for name in names:
        if name == ctx.config["mainBranch"] or git("check-ref-format", "refs/heads/" + name, cwd=ctx.cwd, check=False).returncode:
            raise GrowError(f"invalid package branch {name}")
        tip = claims.branch_tip(ctx, name)
        if not tip or not evidence(name, tip, ctx):
            raise GrowError(f"{name}: needs a valid hand-off or proof at its pushed tip")
        for dep in needs(name):
            if dep not in earlier and not landed_dependency(dep, ctx, base) and not (args.after and dep not in names):
                raise GrowError(f"{name}: dependency {dep} must be earlier or landed on main")
        inputs.append((name, tip))
        earlier.add(name)
    if not inputs:
        raise GrowError("no pushed ready or handed-off inputs to gather")
    if len({sha for _, sha in inputs}) != len(inputs):
        raise GrowError("inputs must have distinct tips")
    return inputs


def alone_inputs(inputs: list[tuple[str, str]], base: str, config: dict, cwd: str, policy: set[str]) -> list[str]:
    globs = config.get("aloneGlobs", {})
    if not isinstance(globs, dict) or any(not isinstance(v, list) or any(not isinstance(p, str) for p in v) for v in globs.values()):
        raise GrowError("aloneGlobs must map kinds to lists of globs")
    kinds = set(config["aloneKinds"])
    patterns = [p for kind, paths in globs.items() if kind in kinds for p in paths]
    if "migration" in kinds:
        patterns += config.get("migrationGlobs", [config.get("migrationsDir", "migrations").rstrip("/") + "/**"])
    patterns += config["benchmarkGlobs"]
    result = []
    for branch, tip in inputs:
        paths = changed(base, tip, cwd)
        alone = bool(policy.intersection(paths)) or any(fnmatch.fnmatchcase(p, glob) for p in paths for glob in patterns)
        for path in paths:
            if path.startswith(config.get("workDir", "work/").rstrip("/") + "/") and path.endswith(".md"):
                for commit in (tip, base):
                    body = git("show", f"{commit}:{path}", cwd=cwd, check=False).stdout
                    alone |= trees.metadata(body).get("kind") in kinds
        if alone:
            result.append(branch)
    return result


def preflight(args, inputs, base: str, config: dict, cwd: str, existing: list[dict]) -> list[str]:
    """Run the actual queue validator in an isolated bare snapshot, before checks.

    This also works for SSH/hosted clients without adding a server command.
    Admission is checked again by the real queue at submission.
    """
    if len(inputs) == 1 and (not args.only or not args.reason or not args.reason.strip()):
        raise GrowError("a single branch needs --only --reason or more inputs")
    if args.override is not None and (not args.override.strip() or len(args.override) > 300):
        raise GrowError("--override needs a reason of 1 to 300 characters")
    if config.get("queueHost") == "local" and config.get("queueMode") != "hosted":
        q = server(config, cwd)
        if (q.state / "policy.hold").exists() or (q.state / "policy-pending").exists():
            raise GrowError("queue policy.hold or policy-pending refuses submission")
    with tempfile.TemporaryDirectory(prefix="grow-ship-preflight-") as temp:
        bare = pathlib.Path(temp) / "repo.git"
        git("clone", "--quiet", "--bare", "--shared", cwd, str(bare), cwd=cwd)
        git("update-ref", "refs/heads/main", base, cwd=bare)
        remote_prefix = f"refs/remotes/{config['remote']}/"
        refs = git("for-each-ref", "--format=%(refname) %(objectname)", remote_prefix,
                   "refs/claims/", "refs/handoffs/", "refs/proofs/", "refs/queue/landed/", cwd=cwd).stdout
        for line in refs.splitlines():
            ref, sha = line.split()
            if ref.startswith(remote_prefix):
                ref = "refs/heads/" + ref.removeprefix(remote_prefix)
                if ref == "refs/heads/main":
                    sha = base
            git("update-ref", ref, sha, cwd=bare)
        q = queue.Queue(bare)
        for record in existing:
            if "order" in record:
                q.save(record)
        for i, (_, sha) in enumerate(inputs, 1):
            git("update-ref", f"refs/queue/inputs/{args.name}/{i}", sha, cwd=bare)
        policy = {p for commit in [base] + [sha for _, sha in inputs] for p in q.policy_files(commit)}
        policy |= {".grow/config.json", ".grow/policy-files.json"}
        alone = alone_inputs(inputs, base, config, cwd, policy)
        if len(inputs) > 1 and alone and not args.override:
            raise GrowError("inputs must ship alone: " + ", ".join(alone) + "; use --override REASON")
        q.validate(args.name, [s for _, s in inputs], [b for b, _ in inputs], common.machine_id(config), [args.override] if args.override else [])
    return alone


@contextlib.contextmanager
def environment(values: dict[str, str]):
    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def worktree(cwd: str, base: str, path: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise GrowError("ship checkout already exists; inspect and remove it before retrying", 2)
    git("-c", "core.hooksPath=/dev/null", "worktree", "add", "--quiet", "--detach", str(path), base, cwd=cwd)
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        overrides = {"core.hooksPath": "/dev/null", "commit.gpgSign": "false", "merge.ff": "true",
                     "merge.log": "false", "rerere.enabled": "false", "merge.autoStash": "false"}
        values = {"GIT_CONFIG_COUNT": str(count + len(overrides))}
        for i, (key, value) in enumerate(overrides.items(), count):
            values.update({f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value})
        with environment(values):
            yield path
    finally:
        if git("worktree", "remove", "--force", str(path), cwd=cwd, check=False).returncode:
            print("cleanup: could not remove ship temporary checkout", file=sys.stderr)


def prove(inputs, base: str, config: dict, cwd: str) -> tuple[int, dict, str]:
    output = io.StringIO()
    with tempfile.TemporaryDirectory(prefix="grow-ship-ready-") as temp:
        with worktree(cwd, base, pathlib.Path(temp) / "tree") as tree:
            args = argparse.Namespace(list=False, no_push=False)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = ready.ready_in(tree, base, inputs, args, config, cwd, ready.time.time())
            head = rev("HEAD", str(tree))
            receipt = ready.load_json(state_dir(cwd) / "proofs" / f"{head}.json") if not code else {}
    print(output.getvalue(), end="")
    return code, receipt, output.getvalue()


def verify(receipt: dict, inputs, base: str, cwd: str) -> None:
    if receipt.get("base") != base or receipt.get("inputs") != [s for _, s in inputs]:
        raise GrowError("bundle proof inputs or base do not match gathered tips")
    with tempfile.TemporaryDirectory(prefix="grow-ship-verify-") as temp:
        with worktree(cwd, base, pathlib.Path(temp) / "tree") as tree:
            head, conflicts = ready.trial_merge(tree, base, inputs)
            actual_tree = git("rev-parse", "HEAD^{tree}", cwd=tree).stdout.strip()
    if conflicts or receipt.get("head") != head or receipt.get("tree") != actual_tree or ready.check_receipt(receipt, head, cwd):
        raise GrowError("bundle proof does not match the deterministic trial merge")


def failures(output: str) -> list[str]:
    # ready also prints progress such as "FAIL check (0.1s)"; only the
    # final summary carries the check's first error line.
    return [line for line in output.splitlines()
            if line.startswith("CONFLICT ") or line.startswith("FAIL ") and ": " in line]


def input_paths(inputs, base: str, cwd: str) -> dict[str, list[str]]:
    """Attribute inherited files to the earlier stack input that changed them."""
    paths = {}
    for branch, tip in inputs:
        parent = None
        for earlier, sha in inputs:
            if earlier != branch and ancestor(sha, tip, cwd) and (parent is None or ancestor(parent, sha, cwd)):
                parent = sha
        paths[branch] = changed(parent or base, tip, cwd)
    return paths


def reduced(inputs, output: str, base: str, ctx: claims.Ctx, alone: list[str]):
    if alone:
        raise GrowError("cannot drop from a bundle containing an alone input")
    errors = failures(output)
    touched = input_paths(inputs, base, ctx.cwd)
    guilty = set()
    for line in errors:
        owners = {b for b, paths in touched.items() if any(p and re.search(r"(?<![\w./-])" + re.escape(p) + r"(?![\w./-])", line) for p in paths)}
        if len(owners) != 1:
            raise GrowError("failures span inputs; inspect main health")
        guilty.update(owners)
    if len(guilty) != 1 or not errors:
        raise GrowError("failures span inputs; inspect main health")
    culprit = next(iter(guilty))
    tip = dict(inputs)[culprit]
    dropped = {b for b, sha in inputs if ancestor(tip, sha, ctx.cwd)}
    survivors = [(b, sha) for b, sha in inputs if b not in dropped]
    grouped = branch_claims(ctx)
    if not survivors or any(set(dependencies(b, grouped)) & dropped for b, _ in survivors):
        raise GrowError("cannot drop: a survivor depends on the culprit or no survivors remain")
    # Durable nudges feed the existing claim-holder notice stream.
    refresh(ctx, main=False)
    changes = []
    for branch in dropped:
        for claim_id, old, record in branch_claims(ctx).get(branch, []):
            record.setdefault("nudges", []).append({"at": int(time()), "by": ctx.me, "session": ctx.session,
                                                    "note": f"ship {ctx.ship_name} dropped {branch}; culprit {culprit}"})
            changes.append((claims.claim_ref(claim_id), make_record(record, base, ctx.cwd), old))
    if changes and not claims.push(ctx, changes):
        raise GrowError("drop notice raced with a claim update; retry", 2)
    print("dropped " + ", ".join(b for b, _ in inputs if b in dropped) + "; kept branches and claims")
    return survivors, sorted(dropped)


def note_failure(name: str, inputs, output: str, base: str, ctx: claims.Ctx) -> None:
    checks = sorted({line.split(":", 1)[0].removeprefix("FAIL ") for line in failures(output) if line.startswith("FAIL ")})
    if not checks:
        return
    history = set(git("rev-list", *[s for _, s in inputs], "--not", base, cwd=ctx.cwd).stdout.split())
    refs = git("for-each-ref", "--format=%(refname)", "refs/ship/failures/", cwd=ctx.cwd).stdout.splitlines()
    for ref in refs:
        previous = read_record(ref, ctx.cwd) or {}
        if previous.get("base") == base and set(previous.get("checks", [])) & set(checks):
            tips = previous.get("inputs")
            if not isinstance(tips, list) or not tips or any(not isinstance(s, str) or not queue.SHA.fullmatch(s) or rev(s, ctx.cwd) != s for s in tips):
                raise GrowError("invalid shared ship failure inputs", 2)
            old = set(git("rev-list", *tips, "--not", base, cwd=ctx.cwd).stdout.split())
            if not old & history:
                raise GrowError("same check failed on unrelated requests; inspect main health")
    ref = f"refs/ship/failures/{name}"
    if not rev(ref, ctx.cwd):
        record = {"name": name, "inputs": [s for _, s in inputs], "base": base, "checks": checks, "at": int(time())}
        if not claims.push(ctx, [(ref, make_record(record, base, ctx.cwd), "")]):
            raise GrowError("cannot record bundle failure", 2)


def heartbeat(inputs, ctx: claims.Ctx) -> None:
    if not claims.fetch(ctx, "refs/claims/*"):
        raise GrowError("cannot refresh claims for ship heartbeat", 2)
    sessions = {record.get("session") for branch, entries in branch_claims(ctx).items()
                for _, _, record in entries if branch in dict(inputs) and record.get("by") == ctx.me}
    changes = []
    for session in sorted(s for s in sessions if s):
        ref = claims.beat_ref(session)
        record = {**(read_record(ref, ctx.cwd) or {}), "by": ctx.me, "session": session, "at": int(time())}
        changes.append((ref, make_record(record, claims.main_sha(ctx), ctx.cwd), rev(ref, ctx.cwd) or ""))
    if changes and not claims.push(ctx, changes):
        raise GrowError("ship heartbeat push failed", 2)


def follow(name: str, inputs, ctx: claims.Ctx, config: dict) -> dict:
    deadline = monotonic() + config["queueWaitMinutes"] * 60
    while True:
        heartbeat(inputs, ctx)
        request = hosted_status(name, ctx.cwd) if config.get("queueMode") == "hosted" else remote_status(config, ctx.cwd, name)
        if not request:
            raise GrowError("unknown request while following")
        if request["state"] in queue.TERMINAL:
            return request
        if monotonic() >= deadline:
            raise GrowError("follower interrupted by deadline; request continues; rerun with --follow", 75)
        sleep(min(config["pollSeconds"], max(0, deadline - monotonic())))


def cleanup(inputs, cwd: str) -> int:
    all_agents = trees.agents(cwd) + trees.agents(cwd, retired=True)
    names = list(dict.fromkeys(r["name"] for r in all_agents if r["branch"] in dict(inputs)))
    incomplete: list[str] = []
    code = trees.cleanup(names, cwd) if names or not all_agents else 0  # same trees call as before
    incomplete += [name for name in names if not queue.read_json(trees.agent_path(name, cwd, True), {}).get("cleanupDone")]
    failed = release_landed(inputs, cwd)
    if code or incomplete or failed:
        detail = ", ".join(incomplete + failed)
        print("landed; cleanup incomplete" + (f": {detail}" if detail else ""), file=sys.stderr)
        return 4
    return 0


def release_landed(inputs, cwd: str) -> list[str]:
    """After landing: release this machine's claims on each landed input, and delete its hand-off
    record and the branch (remote and local) when they still point at the landed tip. Leased pushes,
    one per ref, so a moved ref is kept and reported rather than lost. Returns what could not be done."""
    ctx = trees.context(cwd)
    claims.fetch(ctx, "refs/claims/*", "branches", "refs/handoffs/*")
    failed = []
    for branch, tip in inputs:
        if not trees.landed(tip, ctx):
            failed.append(f"{branch} not landed at {tip[:12]}")
            continue
        for claim_id, (sha, record) in sorted(claims.all_claims(ctx).items()):
            mine = ctx.me in (record.get("by"), record.get("orchestrator"))
            if record.get("branch") == branch and mine and claim_id not in ctx.locks:
                if claims.push(ctx, [(claims.claim_ref(claim_id), None, sha)]):
                    claims.mark(ctx, record.get("session", ctx.session), claim_id, False)
                    print(f"released {claim_id}")
                else:
                    failed.append(f"release {claim_id}")
        handoff = f"refs/handoffs/{tip}"
        if rev(handoff, cwd) and not claims.push(ctx, [(handoff, None, rev(handoff, cwd))]):
            failed.append(f"delete {handoff}")
        if claims.branch_tip(ctx, branch) == tip:
            if claims.push(ctx, [(f"refs/heads/{branch}", None, tip)]):
                print(f"deleted remote branch {branch}")
            else:
                failed.append(f"delete remote branch {branch}")
        current = git("branch", "--show-current", cwd=cwd, check=False).stdout.strip()
        if rev(f"refs/heads/{branch}", cwd) == tip and current != branch:
            git("branch", "-D", branch, cwd=cwd, check=False)
    return failed


def wait_after(args, ctx: claims.Ctx, config: dict, base: str, inputs) -> str:
    target = args.after
    if not target:
        return base
    deadline = monotonic() + (args.after_timeout if args.after_timeout is not None else config["afterTimeoutMinutes"]) * 60
    initial = records(config, ctx.cwd, target)
    request = next((r for r in initial if r["name"] == target), None)
    # Slash/glob/dot identifies a path; a bare unknown name is a request typo.
    paths = git("ls-tree", "-r", "--name-only", base, cwd=ctx.cwd).stdout.splitlines()
    is_path = any(c in target for c in "/.*?[") or target in paths
    if not request and not is_path:
        raise GrowError("unknown dependency request " + target)
    while True:
        if request:
            if request["state"] in queue.TERMINAL - {"landed"}:
                raise GrowError("dependency request stopped or retired: " + target)
            if request["state"] == "landed":
                return refresh(ctx)
        elif any(fnmatch.fnmatchcase(p, target) for p in git("ls-tree", "-r", "--name-only", base, cwd=ctx.cwd).stdout.splitlines()):
            return base
        if monotonic() >= deadline:
            raise GrowError("dependency wait timed out", 75)
        heartbeat(inputs, ctx)
        sleep(min(config["afterPollSeconds"], max(0, deadline - monotonic())))
        base = refresh(ctx)
        if request:
            request = hosted_status(target, ctx.cwd) if config.get("queueMode") == "hosted" else remote_status(config, ctx.cwd, target)


def merge_after(inputs, base: str, ctx: claims.Ctx, config: dict):
    refresh(ctx, main=False)
    for branch, tip in inputs:
        pushed = git("ls-remote", ctx.remote, f"refs/heads/{branch}", cwd=ctx.cwd, timeout=ctx.net).stdout.split()
        if not pushed or pushed[0] != tip or not evidence(branch, tip, ctx):
            raise GrowError(f"{branch}: moved or hand-off withdrawn during dependency wait")
    merged = []
    # union_file uses only its tree/path arguments; no server or policy mutation.
    union = queue.Queue.union_file
    for branch, tip in inputs:
        with tempfile.TemporaryDirectory(prefix="grow-ship-after-") as temp:
            with worktree(ctx.cwd, tip, pathlib.Path(temp) / "tree") as tree:
                proc = git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "merge", "--no-commit", "--no-ff", base, cwd=tree, check=False)
                if proc.returncode:
                    files = git("diff", "--name-only", "--diff-filter=U", cwd=tree).stdout.splitlines()
                    if not files or any(not any(fnmatch.fnmatchcase(p, g) for g in config.get("appendOnly", [])) or not union(None, tree, p) for p in files):
                        raise GrowError(f"{branch}: conflict merging dependency main")
                if rev("MERGE_HEAD", str(tree)):
                    env = dict(os.environ, **ready.IDENTITY)
                    proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "commit", "--no-edit"], cwd=tree, env=env, capture_output=True, text=True)
                    if proc.returncode:
                        raise GrowError("cannot commit dependency merge", 2)
                head = rev("HEAD", str(tree))
                merged.append((branch, head))
    # Publish only after every input merges cleanly. Retain local trees untouched.
    changes = []
    for (branch, old), (_, head) in zip(inputs, merged):
        if old == head:
            continue
        changes.append((f"refs/heads/{branch}", head, old))
        record = {"kind": "handoff", "branch": branch, "head": head, "by": ctx.me,
                  "session": ctx.session, "at": int(time()), "friction": "dependency main merged by ship", "carriedFrom": old}
        changes.append((f"refs/handoffs/{head}", make_record(record, head, ctx.cwd), ""))
        changes.extend(trees.handoff_changes(branch, ctx))
    if changes:
        argv = ["push", "--atomic", "--porcelain", *[f"--force-with-lease={ref}:{old}" for ref, _, old in changes], ctx.remote,
                *[f"{new}:{ref}" if new else f":{ref}" for ref, new, _ in changes]]
        git(*argv, cwd=ctx.cwd, timeout=ctx.net)
        refresh(ctx, main=False)
        for branch, head in merged:
            git("update-ref", f"refs/remotes/{ctx.remote}/{branch}", head, cwd=ctx.cwd)
    return merged


def run(args, cwd: str) -> int:
    config = settings(cwd)
    ctx = claims.Ctx(cwd)
    ctx.config.update(config)
    ctx.ship_name = args.name
    queue.validate_name(args.name)
    known = records(config, cwd, args.name)
    old = next((r for r in known if r["name"] == args.name), None)
    if old and not args.resubmit:
        if args.branches or args.bundle or args.without or args.only or args.after or not args.follow:
            raise GrowError("request name already used; resume with NAME --follow")
        saved = queue.read_json(state_dir(cwd) / "ship" / f"{args.name}.json", {})
        name = saved.get("submittedName", args.name)
        if name != args.name:
            old = hosted_status(name, cwd) if config.get("queueMode") == "hosted" else remote_status(config, cwd, name)
        if config.get("queueMode") != "hosted":
            inputs = list(zip(old["branches"], old["inputs"]))
        else:
            if not saved:
                if not common.fetch_refs("refs/ship/requests/*", ctx.remote, cwd, timeout=ctx.net):
                    raise GrowError("cannot fetch hosted ship audit records", 2)
                saved = read_record(f"refs/ship/requests/{name}", cwd) or {}
            if not saved.get("inputs") or len(saved["inputs"]) != len(saved.get("branches", [])):
                raise GrowError("hosted follower needs its ship input audit record", 2)
            inputs = list(zip(saved["branches"], saved["inputs"]))
        request = follow(name, inputs, ctx, config)
        return cleanup(inputs, cwd) if request["state"] == "landed" else 1
    if args.resubmit and (not old or old["state"] not in queue.STOPPED or old.get("owner") != ctx.me):
        raise GrowError("--resubmit needs this machine's stopped request")
    if args.resubmit and config.get("queueMode") == "hosted":
        raise GrowError("hosted repairs require a fresh request name")
    base = refresh(ctx)
    inputs = gather(args, ctx, base)
    if args.after:
        base = wait_after(args, ctx, config, base, inputs)
        inputs = merge_after(inputs, base, ctx, config)
        grouped, earlier = branch_claims(ctx), set()
        for branch, _ in inputs:
            for dep in dependencies(branch, grouped):
                if dep not in earlier and not landed_dependency(dep, ctx, base):
                    raise GrowError(f"{branch}: dependency {dep} remains unsatisfied after waiting")
            earlier.add(branch)
        known = records(config, cwd, args.name)
    alone = preflight(args, inputs, base, config, cwd, known)
    if args.resubmit and (len(inputs) != len(old["inputs"]) or not all(ancestor(a, b, cwd) for a, (_, b) in zip(old["inputs"], inputs))):
        raise GrowError("resubmitted inputs must descend from stopped inputs in order")
    path = state_dir(cwd) / "ship" / f"{args.name}.json"
    job = {"name": args.name, "base": base, "inputs": [s for _, s in inputs], "branches": [b for b, _ in inputs],
           "onlyReason": args.reason, "override": args.override, "dropped": [], "at": int(time())}
    queue.write_json(path, job)
    with worktree(cwd, base, path.with_suffix("")) as checkout:
        # Common state is shared, but checks and tools see only the frozen checkout.
        check_cwd = str(checkout)
        dropped_once = False
        while True:
            code, proof, output = prove(inputs, base, config, check_cwd)
            if code:
                if code != 1:
                    return code
                note_failure(args.name, inputs, output, base, ctx)
                if not args.auto_drop or dropped_once:
                    return 1
                if args.resubmit:
                    raise GrowError("dropping changes a stopped request's inputs; use a fresh request name")
                inputs, dropped = reduced(inputs, output, base, ctx, alone)
                job["dropped"] += dropped
                dropped_once = True
                # Automatic survivor repairs retain a recorded reason even for one survivor.
                job["repairReason"] = "survivors after dropping an attributed culprit"
                job.update(inputs=[s for _, s in inputs], branches=[b for b, _ in inputs])
                queue.write_json(path, job)
                continue
            verify(proof, inputs, base, check_cwd)
            # Refuse races: no new branch tip or revoked readiness sneaks past proof.
            refresh(ctx, main=False)
            for branch, tip in inputs:
                current = git("ls-remote", ctx.remote, f"refs/heads/{branch}", cwd=cwd, timeout=ctx.net).stdout.split()
                if not current or current[0] != tip or not evidence(branch, tip, ctx):
                    raise GrowError(f"{branch}: input moved or hand-off withdrawn during ready")
            name = job.get("submittedName", args.name)
            if config.get("queueMode") == "hosted":
                request = queue_hosted.submit(name, [s for _, s in inputs], [b for b, _ in inputs], cwd=check_cwd)
            else:
                # A solo reason is metadata, never an isolation-policy override.
                local_repo = {"GROW_QUEUE_REPO": str((pathlib.Path(cwd) / config["queueRepo"]).resolve())} if config.get("queueHost") == "local" else {}
                with environment(local_repo):
                    request = queue_client.submit(name, [s for _, s in inputs], [b for b, _ in inputs], cwd=check_cwd,
                                                  resubmit=args.resubmit and not dropped_once, overrides=[args.override] if args.override else [])
            job.update(inputs=[s for _, s in inputs], branches=[b for b, _ in inputs], proof=proof, request=request,
                       submittedName=name, state="submitted")
            queue.write_json(path, job)
            # Durable git audit metadata supplements the queue's deliberately small schema.
            ref = f"refs/ship/requests/{name}"
            record = {k: job.get(k) for k in ("name", "inputs", "branches", "onlyReason", "override", "dropped", "repairReason", "at")}
            old_ref = rev(ref, cwd) or ""
            if not claims.push(ctx, [(ref, make_record(record, base, cwd), old_ref)]):
                raise GrowError("submitted; could not publish ship audit record; resume with --follow", 2)
            if not args.follow:
                print(f"submitted {name}; resume with ship {name} --follow")
                return 0
            request = follow(name, inputs, ctx, config)
            job.update(request=request, state=request["state"])
            queue.write_json(path, job)
            if request["state"] == "landed":
                return cleanup(inputs, cwd)
            if request["state"] != "failed" or not args.auto_drop or dropped_once or request.get("ciExitCode") != 1:
                return 1
            # Only local queues expose complete CI logs with the current API.
            if config.get("queueHost") != "local" or config.get("queueMode") == "hosted":
                raise GrowError("CI isolation requires attributable FAIL lines; queue does not expose logs")
            candidate = request.get("candidate")
            if not isinstance(candidate, str) or not queue.SHA.fullmatch(candidate):
                raise GrowError("failed request has no candidate evidence")
            output = (server(config, cwd).state / "ci" / candidate / "log").read_text(encoding="utf-8")
            note_failure(name, inputs, output, base, ctx)
            inputs, dropped = reduced(inputs, output, base, ctx, alone)
            job["dropped"] += dropped
            job["submittedName"] = args.name[:54] + "-survivors"
            if any(r["name"] == job["submittedName"] for r in records(config, cwd, job["submittedName"])):
                raise GrowError("survivor request name already used; inspect its outcome")
            job["repairReason"] = "survivors after attributed queue CI failure"
            dropped_once = True


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow ship")
    p.add_argument("name", nargs="?")
    p.add_argument("branches", nargs="*")
    p.add_argument("--bundle")
    p.add_argument("--without", action="append", default=[])
    p.add_argument("--only", action="store_true")
    p.add_argument("--reason")
    p.add_argument("--override")
    p.add_argument("--resubmit", action="store_true")
    drop = p.add_mutually_exclusive_group()
    drop.add_argument("--auto-drop", action="store_true")
    drop.add_argument("--no-drop", dest="auto_drop", action="store_false")
    p.set_defaults(auto_drop=False, follow=True)
    p.add_argument("--after")
    p.add_argument("--after-timeout", type=float)
    watching = p.add_mutually_exclusive_group()
    watching.add_argument("--follow", dest="follow", action="store_true")
    watching.add_argument("--no-follow", dest="follow", action="store_false")
    p.add_argument("--stop")
    p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    return p


def start(args, argv: list[str], cwd: str) -> int:
    name = args.stop or args.name
    if not name:
        raise GrowError("ship requires NAME or --stop NAME")
    queue.validate_name(name)
    folder = state_dir(cwd) / "ship"
    folder.mkdir(parents=True, exist_ok=True)
    control = folder / f"{name}.process.json"
    with queue.lock(folder / f"{name}.lock", False) as acquired:
        if not acquired:
            raise GrowError("ship launcher busy; retry")
        process = queue.read_json(control, {})
        if args.stop:
            harness.stop(process.get("pid"), process.get("identity"))
            print(f"stopped follower {name}; submitted request continues")
            return 75
        if harness.alive(process.get("pid")):
            raise GrowError("ship is already running; inspect its log or use --stop")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(pathlib.Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")]), PYTHONDONTWRITEBYTECODE="1")
        log_path = folder / f"{name}.log"
        with log_path.open("a", encoding="utf-8") as log:
            log_start = log.tell()
            child = subprocess.Popen([sys.executable, "-m", "grow.ship", "--_worker", *argv], cwd=cwd,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True, env=env)
        harness._children[child.pid] = child
        queue.write_json(control, {"pid": child.pid, "identity": harness.process_identity(child.pid)})
    try:
        code = child.wait()
        with log_path.open(encoding="utf-8") as log:
            log.seek(log_start)
            print(log.read(), end="")
        return code
    except KeyboardInterrupt:
        harness.stop(child.pid)
        return 75
    finally:
        if child.poll() is not None:
            harness._children.pop(child.pid, None)


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    previous = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if args.after_timeout is not None and args.after_timeout < 0:
            raise GrowError("--after-timeout must be nonnegative")
        if args._worker:
            if not args.name or args.stop:
                raise GrowError("worker requires NAME")
            return run(args, os.getcwd())
        return start(args, argv, os.getcwd())
    except KeyboardInterrupt:
        return common.fail("ship: follower interrupted; request continues; rerun with --follow", 75)
    except GrowError as exc:
        return common.fail(f"ship: {exc}", exc.code)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return common.fail(f"ship: host/state problem: {exc}", 2)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
