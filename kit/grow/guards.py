"""guard-paths and guard-message (spec/02-hygiene.md).

    grow.py guard-paths [--staged | --range REV | --root DIR]
    grow.py guard-message FILE | --range REV

REV is one git revision expression (A..B, or a single commit for all its history).
Patterns come from .grow/patterns.json (kind -> regex; null disables a built-in kind).
The private denylist (GROW_DENYLIST or .grow/private/denylist) is never echoed.
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import subprocess

from grow.common import EXIT_HOST, EXIT_OK, EXIT_VERDICT, GrowError, load_config, state_dir, toplevel

VERSION = "1"
HINT = "(make it a setting, or add a reviewed allow entry)"
DEFAULT_PATTERNS = {
    "home-path": r"/(home|Users)/[^/\s]+/",
    "private-address": r"\b(10\.\d+|192\.168|172\.(1[6-9]|2\d|3[01])|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b",
    "secret": r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36,}\b"
              r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b|\bsk-[A-Za-z0-9_-]{20,}\b",
}
LOCK_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock", "poetry.lock", "Gemfile.lock",
              "composer.lock", "go.sum", "uv.lock", "bun.lockb", "Pipfile.lock", "flake.lock", "npm-shrinkwrap.json"}
BUILD_DIRS = {"node_modules", "dist", "build", "out", "target", ".next", "coverage", "__pycache__", ".venv"}
BUILD_SUFFIXES = (".lock", ".min.js", ".min.css", ".map", ".pyc")
REMOTE_URL = re.compile(r"""
    \b(?:ssh|git|file)://\S+                               # ssh://, git://, file://
  | \b[a-z][a-z0-9+.-]*://\S+?\.git(?=[\s)\]>"',;]|/?$)    # any URL ending .git
  | \b[\w.-]+@[\w-]+(?:\.[\w-]+)*:(?!//)[\w~./-]+           # user@host:path
  | (?<![\w:/.-])[\w-]+(?:\.[\w-]+)*:/(?!/)\S*              # host:/path
  | ^Merge\b.*\bof\s+\S+                                    # Merge ... of <url>
""", re.X | re.I)
TOOLS = (r"claude|anthropic|openai|chatgpt|codex|copilot|gemini|cursor|devin|aider|windsurf|codeium"
         r"|tabnine|\[bot\]|noreply@[\w.-]*(?:anthropic|openai)")
ALWAYS_ATTRIBUTION = re.compile(r"^\s*(generated-by|assisted-by|ai-assisted|ai-generated)\s*:", re.I)
CREDIT_TRAILER = re.compile(r"^\s*(co-authored-by|created-by|written-by|authored-by)\s*:", re.I)
CREDIT_LINE = re.compile(r"\b(generated|created|written|authored|assisted|made|built|co-authored)\s+"
                         r"(with|by|using|via|in)\b", re.I)


# --- shared loading ----------------------------------------------------------------

def load_patterns(root: pathlib.Path) -> dict[str, str]:
    patterns = dict(DEFAULT_PATTERNS)
    path = root / ".grow" / "patterns.json"
    if path.is_file():
        try:
            patterns.update(json.loads(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise GrowError(".grow/patterns.json is not valid JSON", EXIT_HOST) from exc
    return {k: v for k, v in patterns.items() if v}


def compile_patterns(patterns: dict[str, str]) -> dict[str, re.Pattern]:
    try:
        return {kind: re.compile(rx) for kind, rx in patterns.items()}
    except re.error as exc:
        raise GrowError(f".grow/patterns.json: bad pattern: {exc}", EXIT_HOST) from exc


def load_denylist(root: pathlib.Path) -> list[str]:
    path = pathlib.Path(os.environ.get("GROW_DENYLIST") or ".grow/private/denylist")
    path = path if path.is_absolute() else root / path
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return sorted({t.strip().lower() for t in lines if t.strip() and not t.strip().startswith("#")})


def scan_line(line: str, patterns: dict[str, re.Pattern], deny: list[str]) -> list[str]:
    kinds = [kind for kind, rx in patterns.items() if rx.search(line)]
    if deny:
        lower = line.lower()
        if any(term in lower for term in deny):
            kinds.append("denylisted")  # never print the term
    return kinds


# --- path guard ----------------------------------------------------------------------

def _git_bytes(root: pathlib.Path, *args: str, input: bytes | None = None) -> bytes:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, input=input)
    if proc.returncode:
        raise GrowError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()[:300]}", EXIT_HOST)
    return proc.stdout


def read_blobs(root: pathlib.Path, shas: list[str]) -> dict[str, bytes]:
    if not shas:
        return {}
    out = _git_bytes(root, "cat-file", "--batch", input="".join(s + "\n" for s in shas).encode())
    blobs, pos = {}, 0
    for sha in shas:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        pos = end + 1
        if len(header) < 3 or header[1] == b"missing":
            continue
        size = int(header[2])
        blobs[sha] = out[pos:pos + size]
        pos += size + 1
    return blobs


def object_format(root: pathlib.Path) -> str:
    return subprocess.run(["git", "rev-parse", "--show-object-format"], cwd=root,
                          capture_output=True, text=True).stdout.strip() or "sha1"


def blob_sha(data: bytes, fmt: str = "sha1") -> str:
    return hashlib.new(fmt, b"blob %d\0" % len(data) + data).hexdigest()


def skipped(path: str, exclude: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name in LOCK_FILES or name.endswith(BUILD_SUFFIXES):
        return True
    if any(part in BUILD_DIRS for part in path.split("/")[:-1]):
        return True
    return any(fnmatch.fnmatch(path, glob) for glob in exclude)


def _index_entries(raw: bytes) -> list[tuple[str, str]]:
    """Parse `git ls-files -s -z` into (path, sha) for regular files."""
    entries = []
    for item in raw.decode("utf-8", "replace").split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        mode, sha, _stage = meta.split()
        if mode in ("100644", "100755"):
            entries.append((path, sha))
    return entries


def targets_staged(root: pathlib.Path) -> list[tuple[str, str]]:
    names = set(_git_bytes(root, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT")
                .decode("utf-8", "replace").split("\0")) - {""}
    return [(p, s) for p, s in _index_entries(_git_bytes(root, "ls-files", "-s", "-z")) if p in names]


def targets_range(root: pathlib.Path, rev: str) -> list[tuple[str, str]]:
    raw = _git_bytes(root, "log", "-m", "--format=", "--raw", "-z", "--no-abbrev", "--no-renames",
                     "--diff-filter=ACMRT", rev, "--").decode("utf-8", "replace").split("\0")
    found, i = set(), 0
    while i < len(raw):
        item = raw[i].strip()
        if item.startswith(":") and i + 1 < len(raw):
            _old_mode, new_mode, _old, new, _status = item[1:].split()
            if new_mode in ("100644", "100755"):
                found.add((raw[i + 1], new))
            i += 2
        else:
            i += 1
    return sorted(found)


def targets_root(root: pathlib.Path, directory: str) -> tuple[list[tuple[str, str]], dict[str, bytes]]:
    """Tracked files under directory, read from the working tree (or the blob when sparse)."""
    rel = os.path.relpath(pathlib.Path(directory).resolve(), root)
    entries = _index_entries(_git_bytes(root, "ls-files", "-s", "-z", "--", "." if rel == "." else rel))
    targets, contents, fmt = [], {}, object_format(root)
    for path, sha in entries:
        file = root / path
        if file.is_file() and not file.is_symlink():
            data = file.read_bytes()
            sha = blob_sha(data, fmt)
            contents[sha] = data
        targets.append((path, sha))
    return targets, contents


class Cache:
    """Hits per blob SHA, keyed by patterns, denylist digest and guard version."""

    def __init__(self, root: pathlib.Path, patterns: dict[str, str], deny: list[str]):
        digest = hashlib.sha256(json.dumps([VERSION, patterns, deny], sort_keys=True).encode()).hexdigest()[:20]
        self.path = state_dir(str(root)) / "guard-cache" / f"{digest}.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.dirty = False

    def get(self, sha: str):
        return self.data.get(sha)

    def put(self, sha: str, hits: list) -> None:
        self.data[sha] = hits
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.path)


def load_allow(root: pathlib.Path) -> tuple[list[dict], list[str]]:
    path = root / ".grow" / "allow.json"
    if not path.is_file():
        return [], []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return [], [".grow/allow.json:1: not valid JSON"]
    good, problems = [], []
    for i, entry in enumerate(entries if isinstance(entries, list) else [None]):
        ok = (isinstance(entry, dict) and entry.get("path") and entry.get("kind")
              and re.search(r"\d{4}-\d{2}-\d{2}", str(entry.get("reason", ""))))
        if ok:
            good.append(entry)
        else:
            problems.append(f".grow/allow.json:1: entry {i} needs path, kind and a reason with a date")
    return good, problems


def allowed(allow: list[dict], path: str, kind: str, line: str) -> bool:
    return any(a["path"] == path and a["kind"] == kind and a.get("contains", "") in line for a in allow)


def guard_paths(root: pathlib.Path, targets: list[tuple[str, str]], contents: dict[str, bytes]) -> list[str]:
    config = load_config(str(root))
    exclude = config.get("guardExclude", [])
    patterns = load_patterns(root)
    compiled, deny = compile_patterns(patterns), load_denylist(root)
    cache = Cache(root, patterns, deny)
    allow, problems = load_allow(root)
    targets = [(p, s) for p, s in targets if not skipped(p, exclude)]
    missing = [s for _, s in targets if cache.get(s) is None and s not in contents]
    contents.update(read_blobs(root, sorted(set(missing))))
    for _, sha in targets:
        if cache.get(sha) is not None or sha not in contents:
            continue
        data = contents[sha]
        hits = []
        if b"\0" not in data[:8192]:  # binary files are skipped
            for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                hits += [[n, kind] for kind in scan_line(line, compiled, deny)]
        cache.put(sha, hits)
    cache.save()
    found = set()
    for path, sha in targets:
        hits = cache.get(sha) or []
        lines = None
        for n, kind in hits:
            entries = [a for a in allow if a["path"] == path and a["kind"] == kind]
            if entries:
                if lines is None:
                    data = contents.get(sha) or read_blobs(root, [sha]).get(sha, b"")
                    lines = data.decode("utf-8", "replace").splitlines()
                if allowed(entries, path, kind, lines[n - 1] if n <= len(lines) else ""):
                    continue
            found.add((path, n, kind))
    return problems + [f"{p}:{n}: {k} {HINT}" for p, n, k in sorted(found)]


def main_paths(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grow.py guard-paths", description="scan files for private data")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--staged", action="store_true", help="staged files (index content)")
    scope.add_argument("--range", metavar="REV", help="blobs added in a revision range, e.g. A..B")
    scope.add_argument("--root", metavar="DIR", help="tracked files under DIR (default: whole repository)")
    args = parser.parse_args(argv)
    root = toplevel()
    contents: dict[str, bytes] = {}
    if args.staged:
        targets = targets_staged(root)
    elif args.range:
        targets = targets_range(root, args.range)
    else:
        targets, contents = targets_root(root, args.root or str(root))
    found = guard_paths(root, targets, contents)
    for line in found:
        print(line)
    return EXIT_VERDICT if found else EXIT_OK


# --- message guard ----------------------------------------------------------------------

def message_lines(text: str, comment: str = "#") -> list[str]:
    lines = []
    for line in text.splitlines():
        if line.startswith(comment):
            if ">8" in line and "-----" in line:  # scissors: everything below is not the message
                break
            continue
        lines.append(line)
    return lines


def message_kinds(text: str, compiled, deny, attribution: bool, comment: str = "#", tools: str = TOOLS) -> list[str]:
    tool = re.compile(tools, re.I)
    kinds: list[str] = []
    for line in message_lines(text, comment):
        found = scan_line(line, compiled, deny)
        if REMOTE_URL.search(line):
            found.append("remote-url")
        if attribution and (ALWAYS_ATTRIBUTION.search(line)
                            or ((CREDIT_TRAILER.search(line) or CREDIT_LINE.search(line)) and tool.search(line))):
            found.append("attribution")
        kinds += [k for k in found if k not in kinds]
    return kinds


def _cutoff(value) -> int | None:
    if not value:
        return None
    moment = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return int(moment.timestamp())


def main_message(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grow.py guard-message", description="scan commit messages")
    parser.add_argument("file", nargs="?", help="commit message file (as commit-msg receives it)")
    parser.add_argument("--range", metavar="REV", help="messages of the commits in a revision range")
    args = parser.parse_args(argv)
    if bool(args.file) == bool(args.range):
        parser.error("give a message file or --range, not both")
    root = toplevel()
    config = load_config(str(root))
    compiled, deny = compile_patterns(load_patterns(root)), load_denylist(root)
    policy_none = str(config.get("attributionPolicy", "allow")).lower() == "none"
    cutoff = _cutoff(config.get("attributionCutoff"))
    tools = TOOLS + "".join("|" + re.escape(t) for t in config.get("attributionTerms", []))
    comment = subprocess.run(["git", "config", "core.commentChar"], cwd=root,
                             capture_output=True, text=True).stdout.strip()
    comment = "#" if comment in ("", "auto") else comment
    found: list[str] = []
    if args.file:
        text = pathlib.Path(args.file).read_text(encoding="utf-8", errors="replace")
        found += [f"commit message: {k}" for k in message_kinds(text, compiled, deny, policy_none, comment, tools)]
    else:
        raw = _git_bytes(root, "log", "--format=%H%x00%ct%x00%B%x1e", args.range, "--").decode("utf-8", "replace")
        for record in raw.split("\x1e"):
            if not record.strip():
                continue
            sha, when, body = record.strip("\n").split("\0", 2)
            exempt = cutoff is not None and int(when) < cutoff
            kinds = message_kinds(body, compiled, deny, policy_none and not exempt, comment, tools)
            found += [f"{sha[:12]}: {k}" for k in kinds]
    for line in found:
        print(line)
    if found:
        print("(kinds only; matched text is never shown)")
    return EXIT_VERDICT if found else EXIT_OK
