"""scope BASE HEAD [--json] [--paths P ...] -- classify a change (spec/05-ready.md#scope).

Rules come from .grow/scope.json **at BASE** (the trusted side), so a change cannot loosen its own
classification:

    {"units":  {"search": ["src/search/**"], "api": ["src/api/**"]},
     "global": ["package.json", "tools/**"],
     "docs":   ["research/**", "prototypes/**"],
     "instructions": ["docs/WORKFLOW.md"]}

Globs: `**` spans directories, `*` and `?` stay inside one path segment, a trailing `/` means
"everything below". `.grow/**` is always global.

A path is docs-eligible when its git mode is regular (100644) and it is Markdown (`.md`), an image
inside a `docs/` directory, or matched by `docs`. It is never docs-eligible when it is an instruction
file (AGENTS.md, files AGENTS.md links to, `instructions` globs), configuration (`.grow/`, any
dot-segment, anything matched by `global`), executable, a symlink or a submodule.

Classification: every path docs-eligible -> docs-only; else any path unmapped and not docs-eligible
-> full; else any global path -> global; else packages:<units>. Empty diff, missing or broken rules,
or a git failure -> full.
"""
from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys

from grow.common import EXIT_OK, GrowError, git, rev

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
REGULAR = "100644"
ALWAYS_GLOBAL = [".grow/**"]


def glob_regex(pattern: str) -> re.Pattern:
    if pattern.endswith("/"):
        pattern += "**"
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def matches(path: str, globs: list[str]) -> bool:
    return any(glob_regex(g).match(path) for g in globs)


def load_rules(base: str, cwd: str | None = None) -> dict | None:
    """scope.json at BASE, or None (fail closed) when absent or malformed."""
    proc = git("show", f"{base}:.grow/scope.json", cwd=cwd, check=False)
    if proc.returncode:
        return None
    try:
        rules = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(rules, dict) or not isinstance(rules.get("units", {}), dict):
        return None
    return rules


def instruction_files(head: str, cwd: str | None = None) -> set[str]:
    """AGENTS.md plus the relative links it contains at HEAD."""
    found = {"AGENTS.md"}
    proc = git("show", f"{head}:AGENTS.md", cwd=cwd, check=False)
    if proc.returncode == 0:
        for target in re.findall(r"\]\(([^)\s#]+)", proc.stdout):
            if "://" not in target and not target.startswith("mailto:"):
                found.add(posixpath.normpath(target.lstrip("/")))
    return found


def changed(base: str, head: str, cwd: str | None = None) -> list[tuple[str, str]]:
    """(path, mode) for every changed path; a rename or copy yields both sides."""
    out = git("diff", "--raw", "-z", "-M", "--no-abbrev", f"{base}...{head}", cwd=cwd).stdout
    fields, result, i = out.split("\0"), [], 0
    while i < len(fields) and fields[i].startswith(":"):
        old_mode, new_mode, _, _, status = fields[i][1:].split(" ")
        if status[0] in "RC":
            result += [(fields[i + 1], old_mode), (fields[i + 2], new_mode)]
            i += 3
        else:
            result.append((fields[i + 1], old_mode if status[0] == "D" else new_mode))
            i += 2
    return result


def modes_at(head: str, paths: list[str], cwd: str | None = None) -> list[tuple[str, str]]:
    """Modes of explicit paths at HEAD; a path absent at HEAD counts as a regular file."""
    result = []
    for path in paths:
        line = git("ls-tree", head, "--", path, cwd=cwd).stdout.strip()
        result.append((path, line.split(" ")[0] if line else REGULAR))
    return result


def docs_eligible(path: str, mode: str, rules: dict, instructions: set[str]) -> bool:
    if mode != REGULAR or path in instructions or matches(path, rules.get("instructions", [])):
        return False
    if any(part.startswith(".") for part in path.split("/")):
        return False
    if matches(path, rules.get("global", []) + ALWAYS_GLOBAL):
        return False
    if path.lower().endswith(".md") or matches(path, rules.get("docs", [])):
        return True
    return path.lower().endswith(IMAGE_EXT) and "docs" in path.split("/")[:-1]


def classify(base: str, head: str, paths: list[str] | None = None, cwd: str | None = None) -> dict:
    result = {"scope": "full", "reason": "", "paths": [], "base": base, "head": head}
    try:
        result["base"], result["head"] = rev(base, cwd) or base, rev(head, cwd) or head
        entries = modes_at(head, paths, cwd) if paths is not None else changed(base, head, cwd)
    except GrowError as exc:
        result["reason"] = f"git failed: {exc}"[:300]
        return result
    result["paths"] = sorted({p for p, _ in entries})
    if not entries:
        result["reason"] = "empty diff"
        return result
    rules = load_rules(result["base"], cwd)
    if rules is None:
        result["reason"] = "no valid .grow/scope.json at base"
        return result
    instructions = instruction_files(result["head"], cwd)
    eligible = {p: docs_eligible(p, m, rules, instructions) for p, m in entries}
    if all(eligible.values()):
        result.update(scope="docs-only", reason="only documentation changed")
        return result
    units, global_paths = {}, []
    for path, _ in entries:
        if matches(path, rules.get("global", []) + ALWAYS_GLOBAL):
            global_paths.append(path)
            continue
        hit = [u for u, globs in rules.get("units", {}).items() if matches(path, globs)]
        for unit in hit:
            units.setdefault(unit, path)
        if not hit and not eligible[path]:
            result["reason"] = f"unmapped path {path}"
            return result
    if global_paths:
        result.update(scope="global", reason=f"global path {global_paths[0]}")
    elif units:
        names = sorted(units)
        result.update(scope="packages:" + ",".join(names),
                      reason="changed " + ", ".join(units[u] for u in names))
    else:
        result["reason"] = "no unit matched"
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grow scope", description="Classify a change.")
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--paths", nargs="+", help="classify these paths (modes read at HEAD) instead of the diff")
    args = parser.parse_args(argv)
    result = classify(args.base, args.head, args.paths)
    if args.json:
        print(json.dumps(result))
    else:
        print(f"{result['scope']}: {result['reason']}")
        for path in result["paths"]:
            print(f"  {path}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
