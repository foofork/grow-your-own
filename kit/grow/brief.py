"""brief: the startup brief (spec/01-instructions.md#startup-brief).

    grow.py brief [--full]

Read-only. Prints what a new session needs within `sessionWords` (.grow/budgets.json), under one
overall deadline of `networkSeconds` (same file, default 10). Sections for parts this repository
has not adopted (.grow/adoption.json steps marked done) are left out. --full lifts the word and
row caps.

Sections, in order: flow pointer; branch and dirty count; claim counts with held claims and
nudges (04); unlanded branches with no claim (04); largest ready packages (03); worktrees no agent
record names (06); queue requests needing attention (08/11); quiet claims with takeover verdicts (04).

Remote sources: "claims" (one fetch of claim, hand-off and proof refs and branches) and "queue"
(the attentionCommand setting, an argument list whose stdout has one line per request needing
attention). A failed source prints `unavailable: <source>` and the brief continues on cached refs.

Injection point: queue_attention(root, config, timeout) -> int | None (None: unavailable).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import signal
import subprocess
import time

from grow import claims
from grow.common import EXIT_HOST, EXIT_OK, GrowError, git, load_config, rev, state_dir, toplevel

DEFAULT_BUDGETS = {"sessionWords": 275, "entries": 3, "entryWords": 24, "networkSeconds": 10}
OPEN_STATES = {"open", "blocked", "parked"}
LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?")
DAY = 86400

clock = time.monotonic  # patched in tests


# --- adoption and budgets -------------------------------------------------------

def adopted_steps(root: pathlib.Path) -> set[int]:
    """Step numbers marked done in .grow/adoption.json. No file means parts 01-02 only."""
    try:
        state = json.loads((root / ".grow" / "adoption.json").read_text(encoding="utf-8"))
        steps = state.get("steps", {})
        return {int(k) for k, v in steps.items() if isinstance(v, dict) and v.get("state") == "done"}
    except (OSError, ValueError, AttributeError):
        return {1, 2}


def load_budgets(root: pathlib.Path) -> dict:
    budgets = dict(DEFAULT_BUDGETS)
    try:
        loaded = json.loads((root / ".grow" / "budgets.json").read_text(encoding="utf-8"))
        budgets.update({k: v for k, v in loaded.items() if k in DEFAULT_BUDGETS and isinstance(v, int) and v > 0})
    except (OSError, ValueError, AttributeError):
        pass  # the budgets check reports a broken file; the brief still runs on defaults
    return budgets


# --- network ----------------------------------------------------------------------

def run_bounded(args: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess | None:
    """Run with a hard deadline; on timeout kill the whole process group. None on timeout or start failure."""
    if timeout <= 0:
        return None
    try:
        proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.kill()
        proc.communicate()
        return None
    return subprocess.CompletedProcess(args, proc.returncode, out, "")


def fetch_claims(root: pathlib.Path, remote: str, timeout: float) -> bool:
    specs = ["+refs/claims/*:refs/claims/*", "+refs/handoffs/*:refs/handoffs/*",
             "+refs/proofs/*:refs/proofs/*", f"+refs/heads/*:refs/remotes/{remote}/*"]
    proc = run_bounded(["git", "fetch", "--quiet", "--prune", remote, *specs], root, timeout)
    return bool(proc) and proc.returncode == 0


def queue_attention(root: pathlib.Path, config: dict, timeout: float) -> int | None:
    command = config.get("attentionCommand")
    if not isinstance(command, list) or not command:
        try:
            from . import monitor  # part 11, when present
        except ImportError:
            return None
        return monitor.attention_count(root, config, timeout)
    proc = run_bounded([str(x) for x in command], root, timeout)
    if not proc or proc.returncode != 0:
        return None
    return sum(1 for line in proc.stdout.splitlines() if line.strip())


# --- sections ---------------------------------------------------------------------

def flow_pointer(root: pathlib.Path) -> str:
    """The flow is the first link in AGENTS.md (spec 01)."""
    try:
        text = (root / "AGENTS.md").read_text(encoding="utf-8")
    except OSError:
        return "flow: AGENTS.md is missing"
    m = LINK.search(text)
    return f"flow: {m.group(1) if m else 'AGENTS.md'} (follow it from step 1)"


def branch_line(root: pathlib.Path) -> str:
    branch = git("branch", "--show-current", cwd=root, check=False).stdout.strip()
    if not branch:
        head = rev("HEAD", str(root))
        branch = f"(detached {head[:10]})" if head else "(no commits)"
    dirty = [x for x in git("status", "--porcelain", "-z", cwd=root).stdout.split("\0") if x]
    return f"branch: {branch}, dirty entries: {len(dirty)}"


def claim_sections(ctx: claims.Ctx, entries: int) -> tuple[list[str], list[str], list[str]]:
    """(counts + held + nudges lines, quiet-claim lines, claimed branch names)."""
    all_ = claims.all_claims(ctx)
    t = claims.now()
    mine = {k: r for k, (_s, r) in all_.items() if r.get("by") == ctx.me}
    quiet = {k: r for k, (_s, r) in all_.items() if claims.is_quiet(ctx, r)}
    unanswered = [(k, n) for k, (_s, r) in all_.items() for n in r.get("nudges", []) if "answer" not in n]
    lines = [f"claims: {len(all_)} total, {len(mine)} held here, {len(quiet)} silent over "
             f"{ctx.silence // 60} min, {len(unanswered)} unanswered nudges"]
    rows = [f"- held {k} ({r.get('branch') or '-'}): {r.get('note', '')}" for k, r in sorted(mine.items())]
    rows += [f"- nudge on {k} by {n.get('by', '?')}: {n.get('note', '')}"
             for k, n in unanswered if k in mine]
    lines += rows[:entries]
    quiet_lines = []
    for k, r in sorted(quiet.items(), key=lambda kv: claims.last_activity(ctx, kv[1])):
        try:
            verdict = claims.verdict(ctx, k, r, None)
            outcome = f"takeover {verdict}"
        except GrowError as exc:
            outcome = f"no takeover: {exc}"
        idle = (t - claims.last_activity(ctx, r)) // 60
        quiet_lines.append(f"- {k} by {r.get('by', '?')}, quiet {idle} min: {outcome}")
    if quiet_lines:
        quiet_lines = [f"quiet claims: {len(quiet_lines)}"] + quiet_lines[:entries]
    branches = {r.get("branch") for _s, r in all_.values() if r.get("branch")}
    return lines, quiet_lines, sorted(branches)


def unlanded_branches(root: pathlib.Path, config: dict, claimed: list[str], entries: int) -> list[str]:
    remote, main = config["remote"], config["mainBranch"]
    main_ref = f"refs/remotes/{remote}/{main}"
    if not rev(main_ref, str(root)):
        return []
    days = int(config.get("briefUnlandedDays", 3))
    cutoff = claims.now() - days * DAY
    out = git("for-each-ref", "--format=%(refname:lstrip=3) %(objectname) %(committerdate:unix)",
              f"refs/remotes/{remote}/", cwd=root).stdout
    found = []
    for line in out.splitlines():
        name, sha, when = line.split()
        if name in (main, "HEAD") or name in claimed or int(when) > cutoff:
            continue
        if git("merge-base", "--is-ancestor", sha, main_ref, cwd=root, check=False).returncode == 0:
            continue
        found.append(name)
    if not found:
        return []
    return [f"unclaimed unlanded branches older than {days} days: {len(found)}"] + \
        [f"- {name}" for name in sorted(found)[:entries]]


def _front_matter(text: str) -> dict:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key.strip()] = [x.strip() for x in value[1:-1].split(",") if x.strip()]
        else:
            meta[key.strip()] = value
    return meta


def ready_packages(root: pathlib.Path, config: dict, entries: int) -> list[str]:
    """Largest ready packages from main's copy of the work items (spec 03#packages)."""
    ref = f"refs/remotes/{config['remote']}/{config['mainBranch']}"
    if not rev(ref, str(root)):
        ref = "HEAD"
    work = config.get("workDir", "work/").rstrip("/")
    listing = git("ls-tree", "-r", "--name-only", ref, "--", f"{work}/open/", f"{work}/closed/",
                  cwd=root, check=False).stdout.split("\n")
    closed = {pathlib.PurePosixPath(p).stem for p in listing if p.startswith(f"{work}/closed/") and p.endswith(".md")}
    alone = set(config.get("aloneKinds", ["migration"]))
    packages: dict[str, list[str]] = {}
    for path in sorted(p for p in listing if p.startswith(f"{work}/open/") and p.endswith(".md")):
        meta = _front_matter(git("show", f"{ref}:{path}", cwd=root, check=False).stdout)
        item = meta.get("id") or pathlib.PurePosixPath(path).stem
        if meta.get("who") != "agent" or meta.get("state") not in OPEN_STATES:
            continue
        name = item if meta.get("kind") in alone or not meta.get("plan") else meta["plan"]
        packages.setdefault(name, [])
        needs = meta.get("needs") or []
        if meta.get("state") == "open" and all(n in closed for n in (needs if isinstance(needs, list) else [needs])):
            packages[name].append(item)
    ranked = sorted(((n, ids) for n, ids in packages.items() if ids), key=lambda kv: (-len(kv[1]), kv[0]))
    if not ranked:
        return ["ready packages: none"]
    return ["ready packages, largest first:"] + \
        [f"- {n}: {len(ids)} ready ({', '.join(ids[:3])})" for n, ids in ranked[:entries]]


def unmanaged_trees(root: pathlib.Path, entries: int) -> list[str]:
    agents = state_dir(str(root)) / "agents"
    named = set()
    for path in agents.glob("*.json") if agents.is_dir() else []:
        try:
            tree = json.loads(path.read_text(encoding="utf-8")).get("tree")
        except (OSError, ValueError, AttributeError):
            continue
        if tree:
            named.add(os.path.realpath(tree))
    out = git("worktree", "list", "--porcelain", cwd=root).stdout
    trees = [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]
    loose = [t for t in trees[1:] if os.path.realpath(t) not in named]  # the first is the main checkout
    if not loose:
        return []
    return [f"worktrees no agent record names: {len(loose)}"] + [f"- {t}" for t in loose[:entries]]


# --- assembly -----------------------------------------------------------------------

def cap_row(line: str, words: int) -> str:
    """Cap a list row at `words` words, the last being the truncation mark."""
    parts = line.split()
    return line if len(parts) <= words else " ".join(parts[:max(words - 1, 1)]) + " …"


def fit(lines: list[str], limit: int, tail: str) -> list[str]:
    """Whole lines within `limit` words; if anything is cut, end with `tail` (counted in the limit)."""
    if sum(len(x.split()) for x in lines) <= limit:
        return lines
    room = limit - len(tail.split())
    kept = []
    for line in lines:
        n = len(line.split())
        if n > room:
            break
        kept.append(line)
        room -= n
    return kept + [tail]


def full_view_command(root: pathlib.Path) -> str:
    script = pathlib.Path(__file__).resolve().parent.parent / "grow.py"
    try:
        shown = script.relative_to(root.resolve()).as_posix()
    except ValueError:
        shown = "grow.py"
    return f"python3 {shown} brief --full"


def build(root: pathlib.Path, full: bool = False) -> list[str]:
    config = load_config(str(root))
    budgets = load_budgets(root)
    steps = adopted_steps(root)
    deadline = clock() + budgets["networkSeconds"]
    entries = 10 ** 6 if full else budgets["entries"]

    def remaining() -> float:
        return deadline - clock()

    head = [flow_pointer(root), branch_line(root)]
    lines: list[str] = []
    unavailable = []
    claim_lines, quiet_lines, claimed = [], [], []
    if 4 in steps:
        if not fetch_claims(root, config["remote"], remaining()):
            unavailable.append("claims")
        ctx = claims.Ctx(str(root))
        claim_lines, quiet_lines, claimed = claim_sections(ctx, entries)
    lines += claim_lines
    if 4 in steps:
        lines += unlanded_branches(root, config, claimed, entries)
    if 3 in steps:
        lines += ready_packages(root, config, entries)
    if 6 in steps:
        lines += unmanaged_trees(root, entries)
    if steps & {8, 11}:
        count = queue_attention(root, config, remaining())
        if count is None:
            unavailable.append("queue")
        else:
            lines.append(f"queue requests needing attention: {count}")
    lines += quiet_lines
    lines = head + [f"unavailable: {source}" for source in unavailable] + lines  # never truncated away
    if full:
        return lines
    lines = [cap_row(x, budgets["entryWords"]) if x.startswith("- ") else x for x in lines]
    return fit(lines, budgets["sessionWords"], f"truncated; full view: {full_view_command(root)}")


def main(argv: list[str], cwd: str | None = None) -> int:
    p = argparse.ArgumentParser(prog="grow.py brief", description=__doc__.splitlines()[0])
    p.add_argument("--full", action="store_true", help="lift the sessionWords and entries caps")
    args = p.parse_args(argv)
    try:
        root = toplevel(cwd)
        lines = build(root, args.full)
    except GrowError as exc:
        print(f"brief: {exc}")
        return exc.code if exc.code != 1 else EXIT_HOST
    print("\n".join(lines))
    return EXIT_OK
