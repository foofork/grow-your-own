"""budgets: context budget check (spec/01-instructions.md#context-budgets).

    grow.py budgets

Reads .grow/budgets.json. Words are whitespace-separated tokens, as `wc -w` counts them.
Every file in the shared skills directory (setting skillsDir) needs a documents entry.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess

from grow.common import EXIT_OK, EXIT_VERDICT, load_config, toplevel

DEFAULT_SKILLS_DIR = ".agents/skills"
ADVICE = "route detail to its owning document"


def words(path: pathlib.Path) -> int:
    return len(path.read_bytes().decode("utf-8", "replace").split())


def skill_files(root: pathlib.Path, skills_dir: str) -> list[str]:
    """Tracked and new (not ignored) files under the skills directory."""
    if not skills_dir or not (root / skills_dir).is_dir():
        return []
    out = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard", "--", skills_dir],
                         cwd=root, capture_output=True).stdout.decode("utf-8", "replace")
    return sorted({p for p in out.split("\0") if p})


def problems(root: pathlib.Path, budgets: dict, skills_dir: str) -> list[str]:
    docs = budgets.get("documents", {})
    out = []
    for rel in skill_files(root, skills_dir):
        if rel not in docs:
            out.append(f"{rel} has no documents entry in .grow/budgets.json")
    for rel, cap in docs.items():
        path = root / rel
        if not isinstance(cap, int) or cap <= 0:
            out.append(f"{rel} has an invalid cap {cap!r}")
        elif not path.is_file():
            out.append(f"{rel} is budgeted but missing")
        elif (n := words(path)) > cap:
            out.append(f"{rel} has {n} words, exceeds {cap}; {ADVICE}")
    routed = budgets.get("routedDocuments", [])
    total = budgets.get("routedTotal")
    for rel in routed:
        if rel not in docs:
            out.append(f"{rel} is routed but has no documents entry")
    if routed and total is not None:
        caps = sum(docs.get(r, 0) for r in routed if isinstance(docs.get(r), int))
        if total >= caps:
            out.append(f"routedTotal {total} does not constrain: it must be less than the sum of routed caps ({caps})")
        actual = sum(words(root / r) for r in routed if (root / r).is_file())
        if actual > total:
            out.append(f"routed documents have {actual} words, exceed routedTotal {total}; {ADVICE}")
    return out


def main(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="grow.py budgets", description=__doc__.splitlines()[0]).parse_args(argv)
    root = toplevel()
    path = root / ".grow" / "budgets.json"
    try:
        budgets = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(".grow/budgets.json is missing")
        return EXIT_VERDICT
    except ValueError:
        print(".grow/budgets.json is not valid JSON")
        return EXIT_VERDICT
    skills_dir = load_config(str(root)).get("skillsDir", DEFAULT_SKILLS_DIR)
    found = problems(root, budgets, skills_dir)
    for line in found:
        print(line)
    return EXIT_VERDICT if found else EXIT_OK
