"""ratchets: count-only baselines of known violations (spec/01-instructions.md#ratchets-optional).

    grow.py ratchets check [--base REF] [--tighten] [--name NAME]
    grow.py ratchets count NAME

.grow/ratchets.json lists the ratchets:

    {"ratchets": [{"name": "todo", "baseline": ".grow/ratchets/todo.json",
                   "pattern": "TODO", "include": ["src/*"]}]}

Each ratchet counts violations per tracked file, either with `pattern` (a regex; each matching line
of a tracked file that matches an `include` glob counts once) or with `command` (an argument list
run at the root; each stdout line `path:...` counts once for that path). The baseline is JSON
{path: count}.

check fails (exit 1) when, against the base (default: merge-base of HEAD and the remote main):
  - a file has more violations than its baseline entry;
  - a baseline entry is larger than the real count (slack), unless --tighten, which lowers or
    removes such entries and never raises one;
  - a file that is new, or rewritten (at least ratchetRewriteShare of its base lines deleted), has
    any violation;
  - a baseline entry is higher than on the base and the branch's own newest landing note (added
    under notesDir since the base) has no `- <path>: <reason>` line under `## Baseline increases`;
  - the base ref is invalid (fail closed).
Renames (git diff -M) carry baseline keys; --tighten rewrites a carried key to the new path.
Hooks must not pass --tighten: only an agent or person rewrites a baseline.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import re
import subprocess

from grow.common import EXIT_HOST, EXIT_OK, EXIT_VERDICT, GrowError, git, load_config, rev, toplevel

CONFIG = ".grow/ratchets.json"
NOTE_HEADING = "## Baseline increases"
LOCATED = re.compile(r"^([^:\s][^:]*):")


# --- configuration ----------------------------------------------------------------

def load_ratchets(root: pathlib.Path) -> list[dict]:
    path = root / CONFIG
    if not path.is_file():
        return []
    try:
        ratchets = json.loads(path.read_text(encoding="utf-8")).get("ratchets", [])
    except (ValueError, AttributeError) as exc:
        raise GrowError(f"{CONFIG} is not valid JSON") from exc
    for r in ratchets:
        if not isinstance(r, dict) or not r.get("name") or not r.get("baseline") \
                or bool(r.get("pattern")) == bool(r.get("command")):
            raise GrowError(f"{CONFIG}: each ratchet needs name, baseline and exactly one of pattern or command")
    return ratchets


def read_baseline(text: str | None, where: str) -> dict[str, int]:
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GrowError(f"{where} is not valid JSON") from exc
    if not isinstance(data, dict) or not all(isinstance(v, int) and v >= 0 for v in data.values()):
        raise GrowError(f"{where} must map paths to non-negative integer counts")
    return {k: v for k, v in data.items() if v > 0}


def write_baseline(path: pathlib.Path, counts: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: counts[k] for k in sorted(counts) if counts[k] > 0}, indent=2) + "\n",
                    encoding="utf-8")


# --- counting ------------------------------------------------------------------------

def tracked(root: pathlib.Path) -> list[str]:
    out = git("ls-files", "-z", cwd=root).stdout
    return [p for p in out.split("\0") if p and (root / p).is_file()]


def count(root: pathlib.Path, ratchet: dict) -> dict[str, int]:
    counts: dict[str, int] = {}
    if ratchet.get("command"):
        try:
            proc = subprocess.run([str(x) for x in ratchet["command"]], cwd=root, capture_output=True, text=True)
        except OSError as exc:
            raise GrowError(f"ratchet {ratchet['name']}: command cannot start: {exc}", EXIT_HOST) from exc
        for line in proc.stdout.splitlines():
            m = LOCATED.match(line)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
        return counts
    pattern = re.compile(ratchet["pattern"])
    include = ratchet.get("include") or ["*"]
    skip = {ratchet["baseline"], CONFIG}
    for rel in tracked(root):
        if rel in skip or not any(fnmatch.fnmatch(rel, g) for g in include):
            continue
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        n = sum(1 for line in text.splitlines() if pattern.search(line))
        if n:
            counts[rel] = n
    return counts


# --- the diff against the base ---------------------------------------------------------------

class Diff:
    """What the working tree changed since base: statuses, renames, rewrites and added notes."""

    def __init__(self, root: pathlib.Path, base: str, share: float):
        self.root, self.base = root, base
        self.added: set[str] = set()
        self.renames: dict[str, str] = {}  # old -> new
        self.rewritten: set[str] = set()
        parts = git("diff", "-M", "--name-status", "-z", base, cwd=root).stdout.split("\0")
        i = 0
        while i < len(parts) and parts[i]:
            status = parts[i]
            if status[0] in "RC":
                old, new = parts[i + 1], parts[i + 2]
                if status[0] == "R":
                    self.renames[old] = new
                else:
                    self.added.add(new)
                i += 3
                continue
            if status[0] == "A":
                self.added.add(parts[i + 1])
            elif status[0] == "M" and self._rewritten(parts[i + 1], share):
                self.rewritten.add(parts[i + 1])
            i += 2

    def _rewritten(self, rel: str, share: float) -> bool:
        stat = git("diff", "--numstat", self.base, "--", rel, cwd=self.root).stdout.split()
        if len(stat) < 2 or not stat[1].isdigit():
            return False  # binary
        before = git("show", f"{self.base}:{rel}", cwd=self.root, check=False).stdout
        lines = len(before.splitlines())
        return lines > 0 and int(stat[1]) >= share * lines

    def fresh(self, rel: str) -> bool:
        return rel in self.added or rel in self.rewritten

    def carry(self, counts: dict[str, int], root: pathlib.Path) -> tuple[dict[str, int], dict[str, str]]:
        """Move keys of renamed files to their new paths. Returns (carried, {old: new} applied)."""
        out, moved = dict(counts), {}
        for old, new in self.renames.items():
            if old in out and new not in out and not (root / old).exists():
                out[new] = out.pop(old)
                moved[old] = new
        return out, moved

    def newest_note(self, notes_dir: str) -> str | None:
        prefix = notes_dir.rstrip("/") + "/"
        notes = sorted(p for p in self.added if p.startswith(prefix) and p.endswith(".md"))  # not renames: on the base
        return notes[-1] if notes else None


def approved_paths(root: pathlib.Path, note: str | None) -> dict[str, str]:
    """{path: reason} from the note's `## Baseline increases` section."""
    if not note or not (root / note).is_file():
        return {}
    approved, inside = {}, False
    for line in (root / note).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("#"):
            inside = line.strip() == NOTE_HEADING
            continue
        m = re.match(r"^\s*[-*]\s+`?([^`:]+?)`?\s*:\s*(\S.*)$", line) if inside else None
        if m:
            approved[m.group(1).strip()] = m.group(2).strip()
    return approved


# --- the check -------------------------------------------------------------------------

def default_base(root: pathlib.Path, config: dict) -> str:
    main = f"refs/remotes/{config['remote']}/{config['mainBranch']}"
    if not rev(main, str(root)):
        main = config["mainBranch"]
    proc = git("merge-base", "HEAD", main, cwd=root, check=False)
    if proc.returncode:
        raise GrowError(f"no merge base between HEAD and {main}; failing closed (pass --base)")
    return proc.stdout.strip()


def check_one(root: pathlib.Path, ratchet: dict, diff: Diff, approved: dict[str, str], note: str | None,
              tighten: bool) -> list[str]:
    name, rel = ratchet["name"], ratchet["baseline"]
    path = root / rel
    baseline = read_baseline(path.read_text(encoding="utf-8") if path.is_file() else None, rel)
    base_text = git("show", f"{diff.base}:{rel}", cwd=root, check=False)
    base_baseline, _ = diff.carry(read_baseline(base_text.stdout if base_text.returncode == 0 else None,
                                                f"{rel} on the base"), root)
    baseline, moved = diff.carry(baseline, root)
    actual = count(root, ratchet)
    problems = []

    slack = {k: v for k, v in baseline.items() if actual.get(k, 0) < v}
    if tighten and (slack or moved):
        baseline = {k: min(v, actual.get(k, 0)) for k, v in baseline.items()}
        baseline = {k: v for k, v in baseline.items() if v > 0}
        write_baseline(path, baseline)
        print(f"{name}: tightened {rel}" + "".join(f"\n  {k}: {v} -> {actual.get(k, 0)}" for k, v in sorted(slack.items()))
              + "".join(f"\n  key {o} -> {n} (renamed)" for o, n in sorted(moved.items())))
    else:
        for k, v in sorted(slack.items()):
            problems.append(f"{name}: {k} baseline {v} exceeds actual {actual.get(k, 0)} (slack); "
                            "run ratchets check --tighten")

    for k, n in sorted(actual.items()):
        if diff.fresh(k):
            problems.append(f"{name}: {k} is new or rewritten and must have no violations; it has {n}")
        elif n > baseline.get(k, 0):
            problems.append(f"{name}: {k} has {n} violations, baseline {baseline.get(k, 0)}; fix the new ones")

    for k, v in sorted(baseline.items()):
        before = base_baseline.get(k, 0)
        if v > before and k not in approved:
            where = f"newest landing note {note}" if note else "no landing note added on this branch"
            problems.append(f"{name}: baseline for {k} rose from {before} to {v} without a "
                            f"'- {k}: <reason>' line under '{NOTE_HEADING}' ({where})")
    return problems


def cmd_check(root: pathlib.Path, config: dict, args) -> int:
    ratchets = [r for r in load_ratchets(root) if not args.name or r["name"] == args.name]
    if args.name and not ratchets:
        raise GrowError(f"no ratchet named {args.name}")
    if not ratchets:
        print(f"no ratchets in {CONFIG}")
        return EXIT_OK
    base = args.base or default_base(root, config)
    if not rev(base, str(root)):
        raise GrowError(f"base ref {base!r} is not a valid commit; failing closed")
    diff = Diff(root, rev(base, str(root)), float(config.get("ratchetRewriteShare", 0.5)))
    note = diff.newest_note(config.get("notesDir", "notes/"))
    approved = approved_paths(root, note)
    problems = []
    for ratchet in ratchets:
        problems += check_one(root, ratchet, diff, approved, note, args.tighten)
    for line in problems:
        print(line)
    return EXIT_VERDICT if problems else EXIT_OK


def cmd_count(root: pathlib.Path, config: dict, args) -> int:
    ratchet = next((r for r in load_ratchets(root) if r["name"] == args.name), None)
    if not ratchet:
        raise GrowError(f"no ratchet named {args.name}")
    print(json.dumps(dict(sorted(count(root, ratchet).items())), indent=2))
    return EXIT_OK


def main(argv: list[str], cwd: str | None = None) -> int:
    p = argparse.ArgumentParser(prog="grow.py ratchets", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check", help="fail on new violations, slack or unapproved baseline increases")
    c.add_argument("--base", help="base ref (default: merge-base of HEAD and the remote main)")
    c.add_argument("--tighten", action="store_true", help="lower or remove slack entries; never raises one")
    c.add_argument("--name", help="check only this ratchet")
    n = sub.add_parser("count", help="print current counts as baseline JSON")
    n.add_argument("name")
    args = p.parse_args(argv)
    root = toplevel(cwd)
    config = load_config(str(root))
    try:
        return {"check": cmd_check, "count": cmd_count}[args.command](root, config, args)
    except GrowError as exc:
        print(str(exc))
        return exc.code
