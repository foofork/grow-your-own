"""check-refs: instruction reference check (spec/01-instructions.md#reference-check).

    grow.py check-refs

Scans AGENTS.md, the shared skills directory and every routed document. Reports
one `path:line: message` per problem and exits 1 if any.

Settings (.grow/config.json): vendorLinks (files that must link to AGENTS.md),
skillsDir (shared skills directory), vendorSkillLinks ({link: target}).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import posixpath
import re
import shlex
import subprocess
import urllib.parse

from grow.common import EXIT_OK, EXIT_VERDICT, load_config, toplevel

ENTRY = "AGENTS.md"
DEFAULT_VENDOR_LINKS = ["CLAUDE.md", "GEMINI.md"]
DEFAULT_SKILLS_DIR = ".agents/skills"
DEFAULT_SKILL_LINKS = {".claude/skills": "../.agents/skills"}

PLACEHOLDER = re.compile(r"[<>*{}$…]|YYYY")
SPAN = re.compile(r"(`+)(.+?)\1")
LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
REF_LINK = re.compile(r"^\s*\[[^\]]+\]:\s*<?([^\s>]+)>?")
FENCE = re.compile(r"^\s*(```+|~~~+)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
INTERPRETERS = re.compile(r"^(python[\d.]*|node|bash|sh|zsh|ruby|perl|deno|bun|tsx|ts-node)$")
SCRIPT_EXT = (".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl")
PREFIX_WORDS = {"env", "exec", "time", "nice", "command"}
IDENT = re.compile(r"^[A-Za-z][\w-]*$")
MAKE_RULE = re.compile(r"^([^\s:#=\t][^:=#]*?)\s*::?(?!=)")
MAKE_INCLUDE = re.compile(r"^-?include\s+(.+)$")


class Repo:
    """Tracked paths (from the index, case-sensitive) and gitignore lookups."""

    def __init__(self, root: pathlib.Path):
        self.root = root
        out = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=root,
                             capture_output=True, check=True).stdout.decode("utf-8", "replace")
        self.files = {p for p in out.split("\0") if p}
        self.dirs = set()
        for path in self.files:
            parts = path.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                self.dirs.add("/".join(parts[:i]))
        self.top = {p.split("/")[0] for p in self.files}
        self._ignored: dict[str, bool] = {}

    def tracked(self, rel: str) -> bool:
        rel = rel.rstrip("/")
        return rel in self.files or rel in self.dirs or rel == ""

    def ignored(self, rel: str) -> bool:
        if rel not in self._ignored:
            proc = subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=self.root, capture_output=True)
            self._ignored[rel] = proc.returncode == 0
        return self._ignored[rel]

    def read(self, rel: str) -> str:
        path = self.root / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
        proc = subprocess.run(["git", "show", f":{rel}"], cwd=self.root, capture_output=True)
        return proc.stdout.decode("utf-8", "replace")  # sparse checkout: read the index blob


def _norm(rel: str) -> str:
    rel = posixpath.normpath(rel)
    return "" if rel == "." else rel


class Checker:
    def __init__(self, root: pathlib.Path, config: dict):
        self.root, self.config = root, config
        self.repo = Repo(root)
        self.problems: list[str] = []
        self._sources: dict[str, str] = {}
        self._make: dict[str, set[str] | None] = {}

    def report(self, where: str, message: str) -> None:
        self.problems.append(f"{where}: {message}")

    # --- symlinks -------------------------------------------------------------

    def check_links_on_disk(self) -> None:
        entry = self.root / ENTRY
        if not entry.is_file():
            self.report(f"{ENTRY}:1", "missing entry file")
        for name in self.config.get("vendorLinks", DEFAULT_VENDOR_LINKS):
            path = self.root / name
            if os.path.lexists(path) and not (path.is_symlink() and path.resolve() == entry.resolve()):
                self.report(f"{name}:1", f"not linked to {ENTRY}")
        skills = self.config.get("skillsDir", DEFAULT_SKILLS_DIR)
        for link, target in self.config.get("vendorSkillLinks", DEFAULT_SKILL_LINKS).items():
            path = self.root / link
            want = (path.parent / target).resolve()
            if os.path.lexists(path) and not (path.is_symlink() and path.resolve() == want):
                self.report(f"{link}:1", f"not linked to {target}")
            elif os.path.lexists(path) and skills and want != (self.root / skills).resolve():
                self.report(f"{link}:1", f"links to {target}, not the shared skills directory {skills}")

    # --- documents --------------------------------------------------------------

    def documents(self) -> list[str]:
        docs = [ENTRY] if (self.root / ENTRY).is_file() else []
        skills = self.config.get("skillsDir", DEFAULT_SKILLS_DIR)
        if skills:
            out = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard", "--", skills],
                                 cwd=self.root, capture_output=True).stdout.decode("utf-8", "replace")
            docs += sorted(p for p in out.split("\0") if p.endswith(".md"))
        budgets = self.root / ".grow" / "budgets.json"
        if budgets.is_file():
            try:
                routed = json.loads(budgets.read_text(encoding="utf-8")).get("routedDocuments", [])
            except (ValueError, AttributeError):
                routed = []
                self.report(".grow/budgets.json:1", "not valid JSON")
            for rel in routed:
                if (self.root / rel).is_file():
                    docs.append(rel)
                else:
                    self.report(f"{rel}:1", "routed document is missing")
        seen, unique = set(), []
        for rel in docs:
            key = (self.root / rel).resolve()
            if key not in seen:
                seen.add(key)
                unique.append(rel)
        return unique

    def check_document(self, rel: str, retired: dict) -> None:
        text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
        fence = None
        for n, line in enumerate(text.splitlines(), 1):
            where = f"{rel}:{n}"
            self.check_retired(where, line, retired)
            marker = FENCE.match(line)
            if fence:
                if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                    fence = None
                else:
                    self.check_command(where, line)
                continue
            if marker:
                fence = marker.group(1)
                continue
            for target in LINK.findall(line) + REF_LINK.findall(line):
                self.check_link(where, rel, target)
            for _, span in SPAN.findall(line):
                self.check_command(where, span)

    def check_retired(self, where: str, line: str, retired: dict) -> None:
        for flag in retired.get("flags", []):
            if re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", line):
                self.report(where, f"retired flag {flag}")
        lower = line.lower()
        for phrase in retired.get("phrases", []):
            if phrase and phrase.lower() in lower:
                self.report(where, f"retired phrase {phrase!r}")

    # --- links ------------------------------------------------------------------

    def check_link(self, where: str, doc: str, target: str) -> None:
        if PLACEHOLDER.search(target) or SCHEME.match(target) or target.startswith(("#", "//")):
            return
        path = urllib.parse.unquote(target.split("#")[0].split("?")[0])
        if not path:
            return
        rel = _norm(path.lstrip("/") if path.startswith("/") else posixpath.join(posixpath.dirname(doc), path))
        if rel == ".." or rel.startswith("../"):
            self.report(where, f"link outside the repository: {target}")
        elif not self.repo.tracked(rel) and not self.repo.ignored(rel):
            self.report(where, f"link to untracked {target}")

    # --- commands -----------------------------------------------------------------

    def check_command(self, where: str, text: str) -> None:
        text = text.strip()
        if text.startswith("$ "):  # shell prompt, not a variable
            text = text[2:]
        if not text or PLACEHOLDER.search(text):
            return
        try:
            lex = shlex.shlex(text, posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            lex.commenters = "#"
            tokens = list(lex)
        except ValueError:
            tokens = text.split()
        segment: list[str] = []
        segments = []
        for tok in tokens:
            if tok and all(c in "();|&" for c in tok):
                segments.append(segment)
                segment = []
            else:
                segment.append(tok)
        segments.append(segment)
        for seg in segments:
            self.check_segment(where, seg, single=len(tokens) == 1)

    def check_segment(self, where: str, seg: list[str], single: bool) -> None:
        while seg and (seg[0] in PREFIX_WORDS or re.match(r"^\w+=", seg[0])):
            seg = seg[1:]
        if not seg:
            return
        head = seg[0]
        if head == "make":
            self.check_make(where, seg[1:])
        elif INTERPRETERS.match(posixpath.basename(head)):
            rest = seg[1:]
            while rest and rest[0].startswith("-"):
                if rest[0] in ("-m", "-c", "-e", "--eval"):
                    return  # module or inline code, not a script file
                rest = rest[1:]
            if rest and ("/" in rest[0] or rest[0].endswith(SCRIPT_EXT)):
                self.check_script(where, rest[0], rest[1:])
        elif head.startswith("./") or ("/" in head and head.endswith(SCRIPT_EXT)):
            self.check_script(where, head, seg[1:])
        elif single:
            self.check_bare_path(where, head)

    def _source(self, script: str) -> str:
        if script not in self._sources:
            parts = [self.repo.read(script)]
            package = posixpath.splitext(script)[0] + "/"  # a dispatcher's sibling package
            parts += [self.repo.read(f) for f in sorted(self.repo.files) if f.startswith(package)]
            self._sources[script] = "\n".join(parts)
        return self._sources[script]

    def check_script(self, where: str, script: str, args: list[str]) -> None:
        if script.startswith("/") or script.startswith("~"):
            return
        rel = _norm(script)
        if rel not in self.repo.files:
            if not self.repo.ignored(rel):
                self.report(where, f"missing script {script}")
            return
        source = self._source(rel)
        if args and not args[0].startswith("-") and IDENT.match(args[0]):
            sub = args[0]
            literal = re.search(r"([\"'])" + re.escape(sub) + r"\1", source)
            case_label = re.search(r"(?:^|[\s|(])" + re.escape(sub) + r"\s*[|)]", source, re.M)
            if not literal and not case_label and not os.path.exists(self.root / sub):
                self.report(where, f"{script} defines no subcommand {sub}")
        for arg in args:
            if arg.startswith("--") and len(arg) > 2:
                flag = arg.split("=", 1)[0]
                if not re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", source):
                    self.report(where, f"{script} has no {flag}")

    def check_bare_path(self, where: str, token: str) -> None:
        if "://" in token:
            return
        path = re.sub(r":\d+$", "", token.split("#")[0])
        path = path[2:] if path.startswith("./") else path
        if "/" not in path or path.split("/")[0] not in self.repo.top:
            return
        rel = _norm(path)
        if not self.repo.tracked(rel) and not self.repo.ignored(rel):
            self.report(where, f"{token} is not a tracked path")

    # --- make -----------------------------------------------------------------------

    def check_make(self, where: str, args: list[str]) -> None:
        directory, makefile, targets = "", None, []
        it = iter(args)
        for arg in it:
            if arg == "-C":
                directory = next(it, "")
            elif arg == "-f":
                makefile = next(it, None)
            elif arg.startswith("-") or "=" in arg:
                continue
            else:
                targets.append(arg)
        if makefile is None:
            makefile = next((posixpath.join(directory, n) for n in ("GNUmakefile", "makefile", "Makefile")
                             if _norm(posixpath.join(directory, n)) in self.repo.files), None)
        if makefile is None:
            self.report(where, "make: no tracked Makefile")
            return
        known = self._targets(_norm(makefile))
        for target in targets:
            if known is not None and target not in known:
                self.report(where, f"make has no target {target}")

    def _targets(self, makefile: str, depth: int = 0) -> set[str] | None:
        if makefile in self._make:
            return self._make[makefile]
        if makefile not in self.repo.files:
            return None
        found: set[str] = set()
        self._make[makefile] = found
        for line in self.repo.read(makefile).splitlines():
            inc = MAKE_INCLUDE.match(line)
            if inc and depth < 5:
                for name in inc.group(1).split():
                    if "$" not in name:
                        found |= self._targets(_norm(posixpath.join(posixpath.dirname(makefile), name)), depth + 1) or set()
                continue
            rule = MAKE_RULE.match(line)
            if rule:
                found.update(t for t in rule.group(1).split() if "%" not in t and "$" not in t)
        return found


def check(root: pathlib.Path, config: dict) -> list[str]:
    checker = Checker(root, config)
    checker.check_links_on_disk()
    retired = {}
    retired_path = root / ".grow" / "retired.json"
    if retired_path.is_file():
        try:
            retired = json.loads(retired_path.read_text(encoding="utf-8"))
        except ValueError:
            checker.report(".grow/retired.json:1", "not valid JSON")
    for rel in checker.documents():
        checker.check_document(rel, retired)
    return checker.problems


def main(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="grow.py check-refs", description=__doc__.splitlines()[0]).parse_args(argv)
    root = toplevel()
    problems = check(root, load_config(str(root)))
    for line in problems:
        print(line)
    return EXIT_VERDICT if problems else EXIT_OK
