"""Upload immutable queue inputs and invoke the bare-repository server."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys

from . import common, queue
from .common import GrowError, git, load_config, machine_id, rev


def submit(name: str, inputs: list[str], branches: list[str], *, cwd: str | None = None,
           resubmit: bool = False, overrides: list[str] | None = None) -> dict:
    cwd = cwd or os.getcwd()
    queue.validate_name(name)
    if not inputs or len(inputs) != len(branches) or len(inputs) != len(set(inputs)):
        raise GrowError("distinct inputs and one branch name per input are required")
    if any(not queue.SHA.fullmatch(s) or rev(s, cwd) != s for s in inputs):
        raise GrowError("inputs must be full commit SHAs")
    if any(not b or "\n" in b or "\r" in b for b in branches):
        raise GrowError("branch names must be nonempty single lines")
    config = load_config(cwd)
    host, repo = config.get("queueHost"), config.get("queueRepo")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host):
        raise GrowError("configure queueHost (or local)")
    if not isinstance(repo, str) or not repo or repo.startswith("-") or "\n" in repo:
        raise GrowError("configure queueRepo")
    remote = config["remote"]
    refs = [f"refs/queue/inputs/{name}/{i}" for i in range(1, len(inputs) + 1)]
    current = git("ls-remote", remote, *refs, cwd=cwd, timeout=config["networkSeconds"]).stdout
    old = {ref: sha for sha, ref in (line.split() for line in current.splitlines())}
    args = ["push", "--atomic", "--porcelain"]
    args += [f"--force-with-lease={ref}:{old.get(ref, '')}" for ref in refs]
    args += [remote] + [f"{sha}:{ref}" for sha, ref in zip(inputs, refs)]
    git(*args, cwd=cwd, timeout=config["networkSeconds"])
    argv = ["submit", name, *inputs, "--repo", repo, "--branches", *branches,
            "--owner", machine_id(config)]
    if resubmit:
        argv.append("--resubmit")
    for reason in overrides or []:
        argv.extend(["--override", reason])
    if host == "local":
        return queue.Queue(pathlib.Path(cwd) / repo).submit(name, inputs, branches, machine_id(config), resubmit, overrides)
    # OpenSSH's wire protocol passes a remote command string through the login shell.
    # Pass separate, POSIX-quoted words (never concatenate unquoted repository content).
    server = ["python3", "grow.py", "queue", *argv]
    try:
        proc = subprocess.run(["ssh", "--", host, *[shlex.quote(word) for word in server]],
                              cwd=cwd, capture_output=True, text=True, timeout=config["networkSeconds"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GrowError("queue SSH unavailable; inspect status before retrying", 2) from exc
    if proc.returncode:
        raise GrowError(proc.stderr.strip() or "queue server refused submission", proc.returncode if proc.returncode in (1, 2, 75) else 2)
    try:
        result = json.loads(proc.stdout)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except ValueError as exc:
        raise GrowError("queue server returned invalid JSON; inspect status before retrying", 2) from exc


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="grow queue-client")
    p.add_argument("name")
    p.add_argument("inputs", nargs="+")
    p.add_argument("--branches", nargs="+", required=True)
    p.add_argument("--resubmit", action="store_true")
    p.add_argument("--override", action="append", default=[])
    args = p.parse_args(argv)
    try:
        print(json.dumps(submit(args.name, args.inputs, args.branches, resubmit=args.resubmit, overrides=args.override), sort_keys=True))
        return 0
    except GrowError as exc:
        return common.fail(f"queue-client: {exc}", exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
