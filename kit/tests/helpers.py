"""Test helpers: throwaway git repositories with a local bare remote."""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

KIT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))


def sh(*args: str, cwd: str | os.PathLike) -> str:
    proc = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)
    if proc.returncode:
        raise AssertionError(f"{args} failed: {proc.stderr}")
    return proc.stdout.strip()


class RepoTest(unittest.TestCase):
    """Each test gets: self.remote (bare), self.repo (clone with one commit on main), self.clone2()."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grow-test-"))
        self.remote = self.tmp / "remote.git"
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote), cwd=self.tmp)
        self.repo = self.clone("repo")
        (self.repo / "README.md").write_text("test\n")
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "commit", "-q", "-m", "init", cwd=self.repo)
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self._env = dict(os.environ)
        os.environ["GROW_MACHINE"] = "m-test00000001"
        os.environ["GROW_SESSION"] = "s-test"
        os.environ["GROW_ADMISSION"] = "count"  # tests must not depend on this host's load
        os.environ["GROW_FILL_LAUNCH"] = "claim"  # fill tests claim only; they never start agent CLIs

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def clone(self, name: str) -> pathlib.Path:
        path = self.tmp / name
        sh("git", "clone", "-q", str(self.remote), str(path), cwd=self.tmp)
        sh("git", "config", "user.name", "Test", cwd=path)
        sh("git", "config", "user.email", "test@example.invalid", cwd=path)
        return path

    def commit(self, path: pathlib.Path, files: dict[str, str], message: str = "change") -> str:
        for name, text in files.items():
            target = path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        sh("git", "add", "-A", cwd=path)
        sh("git", "commit", "-q", "-m", message, cwd=path)
        return sh("git", "rev-parse", "HEAD", cwd=path)
