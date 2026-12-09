"""Shared helpers for the grow-your-own reference kit. Standard library only, Python 3.10+.

Conventions (spec/00-overview.md):
  - local state under <git common dir>/grow/
  - configuration in .grow/config.json, overridable per host with GROW_<NAME>
  - record refs: empty-tree commits whose message is sorted compact JSON
  - exit codes: 0 ok, 1 verdict, 2 host problem, 4 cleanup incomplete, 75 interrupted
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import platform
import re
import subprocess
import sys
import time

EXIT_OK, EXIT_VERDICT, EXIT_HOST, EXIT_CLEANUP, EXIT_INTERRUPTED = 0, 1, 2, 4, 75

DEFAULTS: dict = {
    "remote": "origin",
    "mainBranch": "main",
    "repoSalt": "grow",
    "silenceMinutes": 60,
    "heartbeatSeconds": 300,
    "networkSeconds": 60,
    "lockClaims": ["staging", "queue-freeze"],
    "claimListCacheSeconds": 60,
    "readyWorkers": 6,
    "readyBudgetMinutes": 15,
    "receiptMaxAgeHours": 24,
    "attributionPolicy": "allow",
    "attributionCutoff": None,
    "gatherCap": 3,
    "maxAgents": 3,
    "protectMain": False,
    "profile": "constrained",
    "workDir": "work/",
    "decisionsDir": "decisions",
    "itemKinds": ["bug", "follow-up", "owner-question", "check"],
    "aloneKinds": ["migration"],
    "toolingPlans": ["tooling"],
    "capabilities": [],
    "fillIntervalSeconds": 600,
    "admission": "live",
    "fillLaunch": "agents",
}


class GrowError(Exception):
    """A refusal or failure with an exit code and a one-line message."""

    def __init__(self, message: str, code: int = EXIT_VERDICT):
        super().__init__(message)
        self.code = code


# --- git -------------------------------------------------------------------

def git(*args: str, cwd: str | os.PathLike | None = None, check: bool = True,
        input: str | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                              input=input, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise GrowError(f"git {args[0]} timed out after {timeout}s", EXIT_INTERRUPTED) from exc
    if check and proc.returncode != 0:
        raise GrowError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:300]}")
    return proc


def toplevel(cwd: str | None = None) -> pathlib.Path:
    return pathlib.Path(git("rev-parse", "--show-toplevel", cwd=cwd).stdout.strip())


def common_dir(cwd: str | None = None) -> pathlib.Path:
    out = git("rev-parse", "--git-common-dir", cwd=cwd).stdout.strip()
    path = pathlib.Path(out)
    if not path.is_absolute():
        path = (pathlib.Path(cwd or os.getcwd()) / path).resolve()
    return path


def state_dir(cwd: str | None = None) -> pathlib.Path:
    path = common_dir(cwd) / "grow"
    path.mkdir(parents=True, exist_ok=True)
    return path


def rev(ref: str, cwd: str | None = None) -> str | None:
    proc = git("rev-parse", "--verify", "--quiet", ref + "^{commit}", cwd=cwd, check=False)
    return proc.stdout.strip() or None


def empty_tree(cwd: str | None = None) -> str:
    return git("hash-object", "-t", "tree", "--stdin", "-w", cwd=cwd, input="").stdout.strip()


# --- configuration -----------------------------------------------------------

def load_config(cwd: str | None = None) -> dict:
    """Defaults, then .grow/config.json, then GROW_<NAME> environment overrides."""
    config = dict(DEFAULTS)
    try:
        path = toplevel(cwd) / ".grow" / "config.json"
        if path.exists():
            config.update(json.loads(path.read_text(encoding="utf-8")))
    except GrowError:
        pass
    for key, default in list(config.items()):
        env = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
        if env is None:
            continue
        if isinstance(default, bool):
            config[key] = env.lower() in ("1", "true", "yes")
        elif isinstance(default, int):
            config[key] = int(env)
        elif isinstance(default, float):
            config[key] = float(env)
        elif isinstance(default, list):
            config[key] = [x.strip() for x in env.split(",") if x.strip()]
        else:
            config[key] = env
    return config


# --- records -----------------------------------------------------------------

def dumps(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def make_record(record: dict, parent: str, cwd: str | None = None) -> str:
    """Create (but do not push) an empty-tree commit carrying the record."""
    env_args = ["-c", "user.name=grow", "-c", "user.email=grow@localhost"]
    proc = subprocess.run(["git", *env_args, "commit-tree", empty_tree(cwd), "-p", parent, "-m", dumps(record)],
                          cwd=cwd, capture_output=True, text=True)
    if proc.returncode:
        raise GrowError(f"commit-tree failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def read_record(ref: str, cwd: str | None = None) -> dict | None:
    proc = git("log", "-1", "--format=%B", ref, cwd=cwd, check=False)
    if proc.returncode or not proc.stdout.strip():
        return None
    try:
        value = json.loads(proc.stdout)
        return value if isinstance(value, dict) else {"note": proc.stdout.strip()}
    except json.JSONDecodeError:
        return {"note": proc.stdout.strip()}


def push_create(ref: str, sha: str, remote: str, cwd: str | None = None, timeout: float | None = None) -> bool:
    """First writer wins: succeeds only if the remote ref does not exist."""
    proc = git("push", "--porcelain", f"--force-with-lease={ref}:", remote, f"{sha}:{ref}",
               cwd=cwd, check=False, timeout=timeout)
    return proc.returncode == 0


def push_update(ref: str, sha: str | None, expected: str, remote: str,
                cwd: str | None = None, timeout: float | None = None) -> bool:
    """Leased update (or delete when sha is None) on the value we read."""
    target = f"{sha}:{ref}" if sha else f":{ref}"
    proc = git("push", "--porcelain", f"--force-with-lease={ref}:{expected}", remote, target,
               cwd=cwd, check=False, timeout=timeout)
    return proc.returncode == 0


def fetch_refs(pattern: str, remote: str, cwd: str | None = None, timeout: float | None = None) -> bool:
    """Mirror remote refs matching pattern (e.g. refs/claims/*) locally, pruning deleted ones."""
    proc = git("fetch", "--quiet", "--prune", remote, f"+{pattern}:{pattern}", cwd=cwd, check=False, timeout=timeout)
    return proc.returncode == 0


# --- identity ------------------------------------------------------------------

def _machine_uuid() -> str:
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
            if m:
                return m.group(1)
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            if os.path.exists(path):
                return pathlib.Path(path).read_text().strip()
        if system == "Windows":
            out = subprocess.run(["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography", "/v", "MachineGuid"],
                                 capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"MachineGuid\s+REG_SZ\s+(\S+)", out)
            if m:
                return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return platform.node()


def machine_id(config: dict | None = None) -> str:
    override = os.environ.get("GROW_MACHINE")
    if override:
        return override
    salt = (config or DEFAULTS)["repoSalt"]
    return "m-" + hashlib.sha256(f"{salt}:{_machine_uuid()}".encode()).hexdigest()[:12]


def session_id(explicit: str | None = None, cwd: str | None = None) -> str:
    raw = (explicit or os.environ.get("GROW_SESSION") or os.environ.get("CLAUDE_SESSION_ID")
           or os.environ.get("CODEX_SESSION_ID"))
    if not raw:
        raw = "checkout-" + hashlib.sha256(str(toplevel(cwd)).encode()).hexdigest()[:12]
    return re.sub(r"[^A-Za-z0-9_-]", "-", raw)[:64]


# --- time and output -------------------------------------------------------------

def now() -> int:
    return int(time.time())


def utc(ts: int | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now() if ts is None else ts))


def fail(message: str, code: int = EXIT_VERDICT) -> int:
    print(message, file=sys.stderr)
    return code
