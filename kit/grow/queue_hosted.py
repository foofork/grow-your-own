"""Thin hosted adapter: ordered bundle branch, one PR, hosted merge queue."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile

from . import common, queue
from .common import GrowError, git, load_config, push_create, rev


def gh(argv: list[str], cwd: str) -> str:
    try:
        proc = subprocess.run(["gh", *argv], cwd=cwd, capture_output=True, text=True)
    except OSError as exc:
        raise GrowError("gh is unavailable", 2) from exc
    if proc.returncode:
        raise GrowError(proc.stderr.strip() or "hosted queue refused request")
    return proc.stdout.strip()


def submit(name: str, inputs: list[str], branches: list[str], *, cwd: str | None = None) -> dict:
    cwd = cwd or os.getcwd()
    queue.validate_name(name)
    if not inputs or len(inputs) != len(branches) or len(set(inputs)) != len(inputs):
        raise GrowError("distinct inputs and one branch name per input are required")
    if any(not queue.SHA.fullmatch(s) or rev(s, cwd) != s for s in inputs):
        raise GrowError("inputs must be full commit SHAs")
    if any(not b or "\n" in b or "\r" in b for b in branches):
        raise GrowError("branch names must be nonempty single lines")
    config = load_config(cwd)
    remote, main = config["remote"], config["mainBranch"]
    branch = f"bundle/{name}"
    branch_ref = f"refs/heads/{branch}"
    git("fetch", "--quiet", remote, f"+refs/heads/{main}:refs/remotes/{remote}/{main}", cwd=cwd)
    base = rev(f"refs/remotes/{remote}/{main}", cwd)
    with tempfile.TemporaryDirectory(prefix="grow-hosted-") as temp:
        tree = pathlib.Path(temp) / "tree"
        git("-c", "core.hooksPath=/dev/null", "worktree", "add", "--quiet", "--detach", str(tree), base, cwd=cwd)
        try:
            stamp = max(int(git("log", "-1", "--format=%ct", sha, cwd=cwd).stdout) for sha in [base] + inputs)
            env = dict(os.environ, **queue.IDENTITY, GIT_AUTHOR_DATE=f"@{stamp} +0000", GIT_COMMITTER_DATE=f"@{stamp} +0000")
            for sha, input_branch in zip(inputs, branches):
                proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                                       "merge", "--no-ff", "--no-edit", "-m", f"Input-Branch: {input_branch}\n\nInput-Commit: {sha}", sha],
                                      cwd=tree, env=env, capture_output=True, text=True)
                if proc.returncode:
                    raise GrowError(f"bundle merge conflicts at {input_branch}")
            tip = rev("HEAD", str(tree))
            existing = git("ls-remote", remote, branch_ref, cwd=cwd).stdout.split()
            if existing and existing[0] != tip:
                raise GrowError("bundle name already used with different inputs")
            if not existing and not push_create(branch_ref, tip, remote, cwd):
                raise GrowError("bundle branch changed during upload")
        finally:
            git("worktree", "remove", "--force", str(tree), cwd=cwd, check=False)
            git("worktree", "prune", cwd=cwd, check=False)
        # Reruns after a failed gh call find the same PR instead of creating duplicates.
        listed = gh(["pr", "list", "--head", branch, "--base", main, "--state", "all", "--json", "url,state"], cwd)
        try:
            prs = json.loads(listed)
            if not isinstance(prs, list) or len(prs) > 1:
                raise ValueError()
        except ValueError as exc:
            raise GrowError("gh returned an ambiguous pull request list", 2) from exc
        if prs:
            url = prs[0]["url"]
            if prs[0].get("state") == "CLOSED":
                raise GrowError("bundle pull request is closed; choose a fresh name")
            if prs[0].get("state") == "MERGED":
                return {"branch": branch, "candidate": tip, "url": url, "state": "landed"}
        else:
            body = pathlib.Path(temp) / "body.md"
            body.write_text("Inputs, in merge order:\n\n" + "\n".join(
                f"- {b}: `{s}`" for b, s in zip(branches, inputs)) + "\n", encoding="utf-8")
            url = gh(["pr", "create", "--base", main, "--head", branch, "--title", name, "--body-file", str(body)], cwd)
        # On a branch requiring GitHub's merge queue, --auto enqueues the PR once eligible.
        gh(["pr", "merge", url, "--auto", "--squash"], cwd)
        return {"branch": branch, "candidate": tip, "url": url, "state": "queued"}


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="grow queue-hosted")
    p.add_argument("name")
    p.add_argument("inputs", nargs="+")
    p.add_argument("--branches", nargs="+", required=True)
    args = p.parse_args(argv)
    try:
        print(json.dumps(submit(args.name, args.inputs, args.branches), sort_keys=True))
        return 0
    except GrowError as exc:
        return common.fail(f"queue-hosted: {exc}", exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
