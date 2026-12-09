"""Data-driven, non-interactive agent processes. No vendor decisions live in Python.

.grow/models.json is an ordered list (or {"tools": [...]}); models.json beside
this module supplies examples when it is absent. Prompts are files, passed on
stdin as well as through {brief_file}. Templates also accept {tree}, {model}
and {effort}. A missing resume command starts a fresh session with full context.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import signal
import subprocess
import sys

from .common import EXIT_HOST, GrowError, fail, toplevel

_children: dict[int, subprocess.Popen] = {}


def load_tools(cwd: str | None = None) -> list[dict]:
    path = toplevel(cwd) / ".grow" / "models.json"
    if not path.exists():
        path = pathlib.Path(__file__).with_name("models.json")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        tools = value.get("tools") if isinstance(value, dict) else value
        if not isinstance(tools, list) or not tools:
            raise ValueError("expected a non-empty tools list")
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
                raise ValueError("each tool needs a name")
            if any(not isinstance(tool.get(key, ""), str) for key in ("model", "effort")):
                raise ValueError(f"{tool['name']}: model and effort must be strings")
            for operation in ("start", "resume"):
                cmd = tool.get(operation)
                if operation == "resume" and cmd is None:
                    continue
                if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
                    raise ValueError(f"{tool['name']}: {operation} must be an argument list")
                # Validate placeholders without interpreting arbitrary braces in arguments.
                for arg in cmd:
                    unknown = set(re.findall(r"\{([a-zA-Z_]+)\}", arg)) - {"tree", "brief_file", "model", "effort"}
                    if unknown:
                        raise ValueError(f"{tool['name']}: unknown placeholders {sorted(unknown)}")
            patterns = tool.get("limitPatterns", [])
            if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
                raise ValueError("limitPatterns must be a regex list")
            for pattern in patterns:
                re.compile(pattern)
        return tools
    except (OSError, ValueError, re.error) as exc:
        raise GrowError(f"models.json: {exc}", EXIT_HOST) from exc


def alive(pid: int | None) -> bool:
    """Unknown means alive; child zombies are reaped without waiting."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    child = _children.get(pid)
    if child is not None:
        return child.poll() is None
    try:
        os.kill(pid, 0)
        stat = pathlib.Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().split(") ", 1)[1].startswith("Z"):
            return False
        return True
    except ProcessLookupError:
        return False
    except (OSError, ValueError, IndexError):
        return True


def process_identity(pid: int) -> str | None:
    """A PID alone is unsafe to signal after it has been reused."""
    try:
        proc = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=5)
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def stop(pid: int | None, identity: str | None = None) -> None:
    if not alive(pid):
        return
    if pid in _children:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        return
    if not identity or process_identity(pid) != identity:
        raise GrowError("stop: process identity is unknown; keep the tree", EXIT_HOST)
    try:
        if os.getpgid(pid) != pid:
            raise GrowError("stop: process group is unknown; keep the tree", EXIT_HOST)
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def limitReached(log: str, tool: dict | None = None) -> bool:
    """Output is data: only configured regexes are inspected."""
    return any(re.search(p, log, re.IGNORECASE | re.MULTILINE)
               for p in (tool or {}).get("limitPatterns", []))


class Adapter:
    def __init__(self, tool: dict, log_file: pathlib.Path):
        self.tool, self.log_file = tool, log_file

    def _run(self, operation: str, tree: str, brief: str, model: str, effort: str) -> int:
        values = {"tree": tree, "brief_file": brief, "model": model, "effort": effort}
        template = self.tool.get(operation) or self.tool["start"]
        cmd = []
        for arg in template:
            for key, value in values.items():
                arg = arg.replace("{" + key + "}", value)
            cmd.append(arg)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(brief, "rb") as prompt, self.log_file.open("ab") as log:
                child = subprocess.Popen(cmd, cwd=tree, stdin=prompt, stdout=log,
                                         stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            raise GrowError(f"cannot start {self.tool['name']}: {exc}", EXIT_HOST) from exc
        _children[child.pid] = child
        return child.pid

    def start(self, tree: str, brief: str, model: str = "", effort: str = "medium") -> int:
        return self._run("start", tree, brief, model, effort)

    def resume(self, name: str, message: str, *, tree: str, model: str = "", effort: str = "medium") -> int:
        """message names a complete prompt file prepared by trees.resume_agent."""
        return self._run("resume", tree, message, model, effort)

    alive = staticmethod(alive)

    def limitReached(self, log: str) -> bool:
        return limitReached(log, self.tool)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grow harness")
    parser.add_argument("operation", choices=["list", "limit"], nargs="?", default="list")
    parser.add_argument("name", nargs="?")
    parser.add_argument("log", nargs="?")
    args = parser.parse_args(argv)
    try:
        tools = load_tools()
        if args.operation == "list":
            for tool in tools:
                print(tool["name"], tool.get("model", ""))
            return 0
        tool = next((t for t in tools if t["name"] == args.name), None)
        if not tool or not args.log:
            raise GrowError("limit requires a configured tool name and log file")
        return 0 if limitReached(pathlib.Path(args.log).read_text(encoding="utf-8"), tool) else 1
    except (GrowError, OSError) as exc:
        return fail(str(exc), exc.code if isinstance(exc, GrowError) else EXIT_HOST)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
