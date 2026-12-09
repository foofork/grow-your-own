"""Bare-repository queue (spec 08). All commands accept --repo PATH.

Clock injection: patch now(), time_ns(), monotonic() and sleep() in tests.
run-once owns worker.lock until its bounded batch of requests has been processed.
Admission protects records/ref transactions; runner locks protect installed policy.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import common
from .common import GrowError, git, make_record, read_record, rev

now = common.now
time_ns = time.time_ns
monotonic = time.monotonic
sleep = time.sleep
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
TERMINAL = {"landed", "failed", "conflict", "superseded", "retired"}
STOPPED = {"failed", "conflict", "superseded"}
DEFAULTS = {"speculativeDepth": 2, "runnerSlots": 1, "repairWindowMinutes": 60,
            "pollSeconds": 30, "policyRetrySeconds": 600, "archiveDays": 30,
            "ciBudgetMinutes": 20, "queueWaitMinutes": 240, "appendOnly": []}
IDENTITY = {"GIT_AUTHOR_NAME": "grow queue", "GIT_AUTHOR_EMAIL": "queue@example.invalid",
            "GIT_COMMITTER_NAME": "grow queue", "GIT_COMMITTER_EMAIL": "queue@example.invalid"}


def read_json(path: pathlib.Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise GrowError(f"unreadable queue record: {path.name}", 2) from exc


def write_json(path: pathlib.Path, value) -> None:
    """Durable atomic replacement, including the directory entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".record-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, sort_keys=True, separators=(",", ":"))
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextlib.contextmanager
def lock(path: pathlib.Path, blocking: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def validate_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise GrowError("name must match [a-z0-9][a-z0-9-]{0,63}")


def safe_path(name: str) -> str:
    p = pathlib.PurePosixPath(name)
    if not name or p.is_absolute() or ".." in p.parts or ".git" in p.parts or "\\" in name:
        raise GrowError("policy and appendOnly paths must be relative repository paths")
    return p.as_posix()


def command(value) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(s, str) or not s for s in value):
        raise GrowError("queueCiCommand must be a nonempty argument list")
    return value


def setting_override(value, raw: str):
    if isinstance(value, bool):
        return raw.lower() in ("true", "yes", "1")
    if isinstance(value, int):
        return int(raw)
    if isinstance(value, float):
        return float(raw)
    if isinstance(value, dict) or isinstance(value, list) and raw.startswith("["):
        return json.loads(raw)
    if isinstance(value, list):
        return [s.strip() for s in raw.split(",") if s.strip()]
    return raw


def installed_call(root: pathlib.Path, argv: list[str], quiet: bool = False) -> int:
    """Use the installed package, forwarding termination to its whole process group."""
    env = dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen([sys.executable, "-B", "-m", "grow.queue", *argv], env=env, cwd=root,
                            stdout=subprocess.DEVNULL if quiet else None, start_new_session=True)
    previous = {}
    try:
        def forward(signum, _frame):
            try:
                os.killpg(proc.pid, signum)
            except ProcessLookupError:
                pass
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, forward)
        return proc.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class Queue:
    def __init__(self, repo: str | pathlib.Path, ci_command: list[str] | None = None):
        self.repo = pathlib.Path(repo).resolve()
        if git("rev-parse", "--is-bare-repository", cwd=self.repo).stdout.strip() != "true":
            raise GrowError("--repo must name a bare repository")
        self.state = self.repo / "grow-queue"
        self.requests = self.state / "requests"
        self.requests.mkdir(parents=True, exist_ok=True)
        self.ci_command = command(ci_command) if ci_command else None
        self.stop = threading.Event()
        self.config = self.config_at(self.main_sha())
        self.me = common.machine_id(self.config)

    def main_sha(self) -> str:
        value = rev("refs/heads/main", str(self.repo))
        if not value:
            raise GrowError("bare repository has no main", 2)
        return value

    def show(self, sha: str, path: str) -> str | None:
        out = git("show", f"{sha}:{path}", cwd=self.repo, check=False)
        return out.stdout if out.returncode == 0 else None

    def config_at(self, sha: str) -> dict:
        body = self.show(sha, ".grow/config.json")
        try:
            config = json.loads(body) if body is not None else {}
            if not isinstance(config, dict):
                raise ValueError()
        except ValueError as exc:
            raise GrowError("invalid .grow/config.json") from exc
        # common.load_config cannot read a bare repository. Apply the same env convention.
        result = {**common.DEFAULTS, **DEFAULTS, **config}
        for key, value in list(result.items()):
            env = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
            if env is not None:
                try:
                    result[key] = setting_override(value, env)
                except ValueError as exc:
                    raise GrowError(f"invalid environment setting for {key}") from exc
        for key in ("speculativeDepth", "runnerSlots", "pollSeconds"):
            if not isinstance(result[key], int) or result[key] < 1:
                raise GrowError(f"{key} must be a positive integer")
        return result

    def path(self, name: str) -> pathlib.Path:
        validate_name(name)
        return self.requests / f"{name}.json"

    def get(self, name: str) -> dict:
        record = read_json(self.path(name))
        if not isinstance(record, dict):
            raise GrowError(f"unknown request {name}")
        return record

    def records(self, active: bool = False) -> list[dict]:
        records = [read_json(p) for p in sorted(self.requests.glob("*.json"))]
        return sorted((r for r in records if not active or r["state"] not in TERMINAL),
                      key=lambda r: (r["order"], r["name"]))

    def save(self, request: dict) -> None:
        write_json(self.path(request["name"]), request)

    def transition(self, request: dict, state: str, reason=None) -> None:
        request.update(state=state, reason=reason, at=now())
        request["stateTimes"][state] = now()
        self.save(request)

    def refs(self, prefix: str) -> dict[str, str]:
        out = git("for-each-ref", "--format=%(refname) %(objectname)", prefix, cwd=self.repo).stdout
        return dict(line.split(" ", 1) for line in out.splitlines())

    def transaction(self, changes: list[tuple[str, str | None, str | None]],
                    verifies: list[tuple[str, str]] = ()) -> None:
        lines = ["start"]
        for ref, new, old in changes:
            zero = "0" * len(new or old or self.main_sha())
            lines.append(f"update {ref} {new} {old or zero}" if new else f"delete {ref} {old}")
        lines += [f"verify {ref} {sha}" for ref, sha in verifies]
        lines += ["prepare", "commit", ""]
        git("update-ref", "--stdin", cwd=self.repo, input="\n".join(lines))

    def pins(self, request: dict) -> list[tuple[str, str]]:
        return [(f"refs/queue/requests/{request['name']}/{i}", sha)
                for i, sha in enumerate(request["inputs"], 1)]

    def pins_match(self, request: dict) -> bool:
        actual = self.refs(f"refs/queue/requests/{request['name']}/")
        return actual == dict(self.pins(request))

    def ancestor(self, older: str, newer: str) -> bool:
        return git("merge-base", "--is-ancestor", older, newer, cwd=self.repo, check=False).returncode == 0

    def changed(self, base: str, tip: str) -> list[str]:
        return git("diff", "--name-only", "-z", base, tip, cwd=self.repo).stdout.strip("\0").split("\0")

    def input_changed(self, sha: str) -> list[str]:
        base = git("merge-base", self.main_sha(), sha, cwd=self.repo).stdout.strip()
        return self.changed(base, sha)

    def policy_files(self, sha: str) -> list[str]:
        body = self.show(sha, ".grow/policy-files.json")
        if body is not None:
            try:
                value = json.loads(body)
                paths = value.get("files") if isinstance(value, dict) else value
                if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
                    raise ValueError()
            except ValueError as exc:
                raise GrowError("policy-files.json must be a list or {files: [...]} object") from exc
        else:
            paths = git("ls-tree", "-r", "--name-only", sha, "--", "kit", "scripts", cwd=self.repo).stdout.splitlines()
            paths = [p for p in paths if p in ("kit/grow.py", "scripts/grow.py")
                     or p.startswith(("kit/grow/", "scripts/grow/")) and p.endswith(".py")]
        paths = [safe_path(p) for p in paths]
        return sorted(set(paths + [p for p in (".grow/config.json", ".grow/policy-files.json")
                                   if self.show(sha, p) is not None]))

    def policy_snapshot(self, sha: str) -> dict:
        result = {}
        for path in self.policy_files(sha):
            mode = git("ls-tree", sha, "--", path, cwd=self.repo).stdout.split()
            if not mode or mode[0] not in ("100644", "100755"):
                raise GrowError(f"policy file must be a regular file: {path}")
            data = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=self.repo, capture_output=True)
            if data.returncode:
                raise GrowError(f"cannot read policy file: {path}", 2)
            result[path] = {"data": base64.b64encode(data.stdout).decode("ascii"), "mode": mode[0]}
        return result

    def policy_identity(self) -> str:
        digest = hashlib.sha256()
        for path in sorted((self.state / "policy").rglob("*")):
            if path.is_file():
                digest.update(path.relative_to(self.state / "policy").as_posix().encode() + b"\0")
                digest.update(path.read_bytes() + b"\0")
                digest.update(str(path.stat().st_mode & 0o777).encode() + b"\0")
        return digest.hexdigest()

    def installed_root(self, canary: bool = False) -> pathlib.Path | None:
        if not canary and ((self.state / "policy-pending").exists() or (self.state / "policy.hold").exists()):
            return None
        for prefix in ("kit", "scripts"):
            root = self.state / "policy" / prefix
            module = root / "grow" / "queue.py"
            if (module.is_file() and (root / "grow" / "common.py").is_file()
                    and (canary or module.resolve() != pathlib.Path(__file__).resolve())):
                return root
        return None

    def install(self, snapshot: dict) -> None:
        # All callers hold worker/admission/runner locks (initial install: admission only,
        # before any runner can exist). Replace files without following repository symlinks.
        with tempfile.TemporaryDirectory(prefix=".policy-", dir=self.state) as staging:
            staged = pathlib.Path(staging) / "next"
            staged.mkdir()
            for name, entry in snapshot.items():
                path = staged / safe_path(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("wb") as out:
                    out.write(base64.b64decode(entry["data"]))
                    out.flush()
                    os.fsync(out.fileno())
                path.chmod(0o755 if entry["mode"] == "100755" else 0o644)
            policy = self.state / "policy"
            previous = pathlib.Path(staging) / "previous"
            if policy.exists():
                os.replace(policy, previous)
            try:
                os.replace(staged, policy)
            except OSError:
                if previous.exists():
                    os.replace(previous, policy)
                raise

    def ensure_policy(self) -> None:
        if not (self.state / "policy.json").exists():
            sha = self.main_sha()
            snapshot = self.policy_snapshot(sha)
            self.install(snapshot)
            write_json(self.state / "policy-good.json", snapshot)
            write_json(self.state / "policy.json", {"sha": sha, "identity": self.policy_identity()})

    def admission_check(self) -> None:
        if (self.state / "policy.hold").exists():
            raise GrowError("submissions and testing refused: policy.hold")
        if (self.state / "policy-pending").exists():
            raise GrowError("policy-pending: retry after policy canary")
        self.ensure_policy()

    def guards(self, inputs: list[str], owner: str) -> None:
        main = self.main_sha()
        claims = self.refs("refs/claims/")
        freeze = self.config.get("queueFreezeClaim", "queue-freeze")
        if f"refs/claims/{freeze}" in claims:
            raise GrowError(f"freeze lock claim held: {freeze}")
        touched = set(p for sha in inputs for p in self.input_changed(sha) if p)
        ownership = []
        for ref, claim_sha in claims.items():
            if ref.startswith("refs/claims/session/"):
                continue
            record = read_record(claim_sha, str(self.repo)) or {}
            if record.get("by") == owner:
                continue
            item = ref.removeprefix("refs/claims/")
            paths = list(record.get("paths", []))
            work = self.config.get("workDir", "work").rstrip("/")
            paths += [f"{work}/open/{item}.md", f"{work}/closed/{item}.md"]
            if any(p == q or p.startswith(q.rstrip("/") + "/") for p in touched for q in paths):
                raise GrowError(f"foreign-claimed item: {item}")
            branch = record.get("branch")
            tip = rev(f"refs/heads/{branch}", str(self.repo)) if branch else None
            if tip:
                ownership.append((tip, branch))
        for prefix in ("refs/handoffs/", "refs/proofs/"):
            for ref, record_sha in self.refs(prefix).items():
                record = read_record(record_sha, str(self.repo)) or {}
                head = record.get("head")
                holder = record.get("by", record.get("machine"))
                if holder and holder != owner and head and rev(ref + "^", str(self.repo)) == head:
                    ownership.append((head, record.get("branch", "recorded input")))
        for request in self.records():
            if request["owner"] != owner and request["state"] != "landed":
                ownership.extend(zip(request["inputs"], request["branches"]))
        landed = [ref.removeprefix("refs/queue/landed/") for ref in self.refs("refs/queue/landed/")]
        authorized = list(landed)
        for ref, claim_sha in claims.items():
            record = read_record(claim_sha, str(self.repo)) or {}
            if ref.startswith("refs/claims/queue/") and record.get("by") == owner:
                authorized.extend(s for s in record.get("inputs", []) if isinstance(s, str) and SHA.fullmatch(s) and rev(s, str(self.repo)) == s)
        unlanded = set()
        for sha in inputs:
            unlanded.update(git("rev-list", sha, "--not", main, *authorized, cwd=self.repo).stdout.split())
        for tip, branch in ownership:
            foreign = set(git("rev-list", tip, "--not", main, *landed, cwd=self.repo).stdout.split())
            if foreign & unlanded:
                raise GrowError(f"foreign unlanded commits from {branch}")
        # Sequence prefixes are unique within each directory, including across inputs.
        numbers = {}
        for sha in [main] + inputs:
            for path in git("ls-tree", "-r", "--name-only", sha, cwd=self.repo).stdout.splitlines():
                p = pathlib.PurePosixPath(path)
                match = re.match(r"(\d+)[-_.]", p.name)
                if match and not re.match(r"\d{4}-\d{2}-\d{2}(?:[-_.]|$)", p.name):
                    key = (str(p.parent), int(match[1]))
                    previous = numbers.setdefault(key, path)
                    # Existing collisions are not introduced by an unrelated request.
                    if previous != path and sha != main and path in touched:
                        raise GrowError(f"duplicate numbered-series files: {previous}, {path}")

    def validate(self, name: str, inputs: list[str], branches: list[str], owner: str, overrides: list[str]) -> None:
        validate_name(name)
        if not inputs or len(inputs) != len(set(inputs)) or any(not SHA.fullmatch(s) for s in inputs):
            raise GrowError("inputs must be distinct full SHAs")
        if len(branches) != len(inputs) or any(not b or "\n" in b or "\r" in b for b in branches):
            raise GrowError("one single-line Input-Branch is required per input")
        if any(not isinstance(reason, str) or not reason.strip() or len(reason) > 300 for reason in overrides):
            raise GrowError("each override needs a reason of 1 to 300 characters")
        roots = git("rev-list", "--max-parents=0", self.main_sha(), cwd=self.repo).stdout.split()
        for i, sha in enumerate(inputs, 1):
            if rev(sha, str(self.repo)) != sha or not all(self.ancestor(root, sha) for root in roots):
                raise GrowError("input does not descend from repository history root")
            if rev(f"refs/queue/inputs/{name}/{i}", str(self.repo)) != sha:
                raise GrowError(f"uploaded ref {i} does not equal input")
            self.config_at(sha)
            self.policy_snapshot(sha)
            markers = git("grep", "-I", "-n", "-E", r"^(<{7}|={7}|>{7})( |$)", sha,
                          cwd=self.repo, check=False)
            if markers.returncode == 0:
                raise GrowError(f"input {i} contains conflict markers")
            if markers.returncode != 1:
                raise GrowError("cannot scan input for conflict markers", 2)
        self.guards(inputs, owner)
        if len(inputs) > 1 and not overrides:
            policy = set(self.policy_files(self.main_sha())) | {".grow/config.json", ".grow/policy-files.json"}
            if any(policy.intersection(self.input_changed(sha)) for sha in inputs):
                raise GrowError("policy input must ship alone")

    def next_order(self) -> int:
        last = read_json(self.state / "order.json", {"order": 0})["order"]
        value = max(time_ns(), last + 1)
        write_json(self.state / "order.json", {"order": value})
        return value

    def submit(self, name: str, inputs: list[str], branches: list[str] | None = None,
               owner: str | None = None, resubmit: bool = False, overrides: list[str] | None = None) -> dict:
        owner = owner or self.me
        branches = branches or [f"input-{i}" for i in range(1, len(inputs) + 1)]
        overrides = overrides or []
        with lock(self.state / "admission.lock"):
            self.recover_intents()
            self.admission_check()
            self.validate(name, inputs, branches, owner, overrides)
            old = read_json(self.path(name))
            if old and not resubmit:
                raise GrowError("request already exists; use --resubmit for a stopped request")
            if resubmit and (not old or old["state"] not in STOPPED or old["owner"] != owner):
                raise GrowError("only the owner can resubmit conflict, failed or superseded requests")
            order = self.next_order()
            attempts = []
            if old:
                if len(inputs) != len(old["inputs"]) or not all(self.ancestor(a, b) for a, b in zip(old["inputs"], inputs)):
                    raise GrowError("resubmitted inputs must descend from the stopped inputs in order")
                attempts = old["attempts"] + [{k: old.get(k) for k in
                                             ("inputs", "candidate", "state", "reason", "ciExitCode", "order")}]
                original_order = old.get("originalOrder", old["order"])
                if now() - original_order // 1_000_000_000 <= self.config["repairWindowMinutes"] * 60:
                    order = old["order"]
            request = {"schema": 1, "name": name, "inputs": inputs, "branches": branches,
                       "order": order, "originalOrder": old.get("originalOrder", old["order"]) if old else order,
                       "owner": owner, "overrides": overrides, "state": "submitted",
                       "base": None, "candidate": None, "tree": None, "ciExitCode": None,
                       "reason": None, "stateTimes": {"submitted": now()}, "at": now(),
                       "attempts": attempts, "generation": old.get("generation", 0) + 1 if old else 0,
                       "policy": self.policy_identity()}
            if old and old.get("isolation"):
                request["isolation"] = {**old["isolation"], "phase": "withdrawn"}
            changes = [(ref, sha, old["inputs"][i] if old else None)
                       for i, (ref, sha) in enumerate(self.pins(request))]
            # The same journal also makes first submission crash safe.
            intent = {"request": request, "changes": changes}
            intent_path = self.state / "intents" / f"{name}.json"
            write_json(intent_path, intent)
            self.finish_intent(intent_path, intent)
            return request

    def finish_intent(self, path: pathlib.Path, intent: dict) -> None:
        changes = intent["changes"]
        if not all(rev(ref, str(self.repo)) == new for ref, new, _old in changes):
            self.transaction(changes)
        request = intent["request"]
        # Clear an earlier attempt's marker only after pins have moved atomically.
        (self.state / "cancel" / request["name"]).unlink(missing_ok=True)
        self.save(request)
        path.unlink()

    def recover_intents(self) -> None:
        for path in sorted((self.state / "intents").glob("*.json")):
            intent = read_json(path)
            try:
                self.finish_intent(path, intent)
            except GrowError as exc:
                request = intent["request"]
                self.transition(request, "failed", f"resubmit recovery failed: {exc}")
                path.unlink()

    def commit_tree(self, tree: str, base: str, message: str, order: int) -> str:
        env = dict(os.environ, **IDENTITY, GIT_AUTHOR_DATE=f"@{order // 1_000_000_000} +0000",
                   GIT_COMMITTER_DATE=f"@{order // 1_000_000_000} +0000")
        out = subprocess.run(["git", "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", base],
                             input=message, cwd=self.repo, env=env, capture_output=True, text=True)
        if out.returncode:
            raise GrowError("cannot write candidate commit", 2)
        return out.stdout.strip()

    @contextlib.contextmanager
    def worktree(self, sha: str):
        with tempfile.TemporaryDirectory(prefix="grow-queue-") as temp:
            path = pathlib.Path(temp) / "tree"
            git("-c", "core.hooksPath=/dev/null", "worktree", "add", "--quiet", "--detach", str(path), sha, cwd=self.repo)
            try:
                yield path
            finally:
                git("worktree", "remove", "--force", str(path), cwd=self.repo, check=False)
                git("worktree", "prune", cwd=self.repo, check=False)

    def union_file(self, tree: pathlib.Path, path: str) -> bool:
        versions = []
        for stage in (1, 2, 3):
            out = git("show", f":{stage}:{path}", cwd=tree, check=False)
            if out.returncode and stage != 1:
                return False
            versions.append(out.stdout.splitlines())
        original, ours, theirs = versions
        dated = re.compile(r"^- \d{4}-\d{2}-\d{2}(?:\b|$)")
        fixed = [line for line in (original or ours) if not dated.match(line)]
        if any([line for line in v if not dated.match(line)] != fixed for v in (ours, theirs)):
            return False
        if any(not set(original).issubset(v) for v in (ours, theirs)):
            return False
        result = list(ours)
        result.extend(line for line in theirs if line not in result and dated.match(line))
        (tree / safe_path(path)).write_text("\n".join(result) + "\n", encoding="utf-8")
        git("add", "--", path, cwd=tree)
        return True

    def build_candidate(self, request: dict, base: str) -> tuple[str | None, str | None, list[str]]:
        """Build without changing request state; convenient for deterministic rebuilds."""
        stamp = f"@{request['order'] // 1_000_000_000} +0000"
        env = dict(os.environ, **IDENTITY, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        config = self.config_at(base)
        append_only = {safe_path(p) for p in config["appendOnly"]}
        with self.worktree(base) as tree:
            for sha in request["inputs"]:
                args = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                        "-c", "rerere.enabled=false", "merge", "--no-ff", "--no-edit", "--no-commit", sha]
                out = subprocess.run(args, cwd=tree, env=env, capture_output=True, text=True)
                if out.returncode:
                    files = git("diff", "--name-only", "--diff-filter=U", cwd=tree).stdout.splitlines()
                    unresolved = [p for p in files if p not in append_only or not self.union_file(tree, p)]
                    if unresolved or not files:
                        return None, None, unresolved or ["merge failed"]
                # Commit the intermediate --no-ff merge, so subsequent inputs use its history.
                if (tree / ".git").exists() and git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=tree, check=False).returncode == 0:
                    merged_tree = git("write-tree", cwd=tree).stdout.strip()
                    head = rev("HEAD", str(tree))
                    proc = subprocess.run(["git", "commit-tree", merged_tree, "-p", head, "-p", sha,
                                           "-m", "queue intermediate merge"], cwd=tree, env=env,
                                          capture_output=True, text=True)
                    if proc.returncode:
                        raise GrowError("cannot commit intermediate merge", 2)
                    git("reset", "--hard", proc.stdout.strip(), cwd=tree)
            result = git("write-tree", cwd=tree).stdout.strip()
            title = request["name"]
            notes = sorted(p for p in self.changed(base, rev("HEAD", str(tree))) if p.startswith("notes/") and p.endswith(".md"))
            for path in reversed(notes):
                body = self.show(rev("HEAD", str(tree)), path) or ""
                heading = next((line.lstrip("# ").strip() for line in body.splitlines() if line.startswith("#")), "")
                if heading:
                    title += ": " + heading
                    break
            trailers = [line for sha, branch in zip(request["inputs"], request["branches"])
                        for line in (f"Input-Commit: {sha}", f"Input-Branch: {branch}")]
            candidate = self.commit_tree(result, base, title + "\n\n" + "\n".join(trailers) + "\n", request["order"])
            return candidate, result, []

    def status_path(self, sha: str) -> pathlib.Path:
        return self.state / "ci" / sha / "status"

    def evidence(self, sha: str) -> dict | None:
        return read_json(self.status_path(sha))

    def passed(self, sha: str, policy: str | None = None) -> bool:
        result = self.evidence(sha) or {}
        return result.get("state") == "passed" and result.get("exitCode") == 0 and result.get("policy") == (policy or self.policy_identity())

    def ci_argv(self, sha: str) -> list[str]:
        argv = command(self.ci_command or self.config_at(sha).get("queueCiCommand"))
        policy = self.state / "policy"
        # Resolve scripts to the installed copy, even when the candidate changes that script.
        result = []
        for arg in argv:
            relative = arg.removeprefix("./")
            result.append(str(policy / relative) if not pathlib.Path(relative).is_absolute()
                          and (policy / relative).is_file() else arg)
        return result

    def run_ci(self, sha: str, name: str | None = None, slot: int = 0) -> dict:
        with lock(self.state / f"runner-{slot}.lock"):
            identity = self.policy_identity()
            generation = self.get(name).get("generation", 0) if name else None
            existing = self.evidence(sha)
            if existing and existing.get("policy") == identity and (existing.get("generation") == generation or existing["state"] == "passed"):
                if existing["state"] in ("passed", "failed"):
                    return existing
                if existing["state"] == "running":
                    self.signal_ci(existing)
                    result = {**existing, "state": "failed", "exitCode": 75, "reason": "interrupted run", "at": now()}
                    write_json(self.status_path(sha), result)
                    return result
            result = {"state": "queued", "exitCode": None, "policy": identity, "at": now(), "sha": sha,
                      "generation": generation}
            if existing:
                result["history"] = existing.get("history", []) + [{k: v for k, v in existing.items() if k != "history"}]
            write_json(self.status_path(sha), result)
            started = monotonic()
            proc = None
            try:
                with self.worktree(sha) as tree, (self.status_path(sha).parent / "log").open("w") as log:
                    argv = self.ci_argv(sha)
                    if name and (self.state / "cancel" / name).exists():
                        raise GrowError("cancelled before CI start", 75)
                    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
                    roots = [str(self.state / "policy" / root) for root in ("kit", "scripts")
                             if (self.state / "policy" / root / "grow").is_dir()]
                    env["PYTHONPATH"] = os.pathsep.join(roots + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
                    proc = subprocess.Popen(argv, cwd=tree, env=env, start_new_session=True, stdout=log, stderr=subprocess.STDOUT)
                    result.update(state="running", pgid=proc.pid, worker=os.getpid(), command=argv)
                    write_json(self.status_path(sha), result)
                    # Check again after publishing the process group to close cancel's start race.
                    if name and (self.state / "cancel" / name).exists():
                        self.signal_ci(result)
                    while True:
                        if self.stop.is_set():
                            self.signal_ci(result)
                        try:
                            code = proc.wait(timeout=0.2)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                    # Stop descendants that outlive the command's group leader.
                    self.signal_ci(result)
            except (OSError, GrowError) as exc:
                code = exc.code if isinstance(exc, GrowError) else 2
                result["reason"] = str(exc)
            except BaseException:
                if proc:
                    self.signal_ci(result)
                    proc.wait()
                result.update(state="failed", exitCode=75, reason="interrupted run", at=now())
                write_json(self.status_path(sha), result)
                raise
            if self.stop.is_set():
                code = 75
                result["reason"] = "interrupted run"
            result.update(state="passed" if code == 0 else "failed", exitCode=code, at=now(),
                          seconds=round(monotonic() - started, 3))
            result.pop("pgid", None)
            write_json(self.status_path(sha), result)
            with lock(self.state / "ci-budget.lock"):
                previous = read_json(self.state / "ci-budget.json", {"streak": 0})
                over = result["seconds"] > self.config["ciBudgetMinutes"] * 60
                streak = previous["streak"] + 1 if over else 0
                write_json(self.state / "ci-budget.json", {"streak": streak, "finding": streak >= 3, "at": now()})
            return result

    def signal_ci(self, evidence: dict) -> None:
        pgid = evidence.get("pgid")
        if isinstance(pgid, int) and pgid > 1:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def cancel(self, name: str) -> dict:
        with lock(self.state / "admission.lock"):
            request = self.get(name)
            if request["owner"] != self.me:
                raise GrowError("only the owner machine can cancel")
            if request["state"] == "landed":
                request["cancelTooLate"] = True
                self.save(request)
                return request
            if request["state"] in TERMINAL:
                raise GrowError("only waiting or testing requests can be cancelled")
            write_json(self.state / "cancel" / name, {"by": self.me, "at": now()})
            if request.get("candidate"):
                self.signal_ci(self.evidence(request["candidate"]) or {})
            if request["state"] != "promoting":
                self.transition(request, "superseded", "cancelled by its submitter")
        with lock(self.state / "worker.lock", False) as acquired:
            if not acquired:
                request["message"] = "cancel pending"
        return request

    def retire(self, name: str, reason: str) -> dict:
        with lock(self.state / "admission.lock"):
            request = self.get(name)
            if not reason.strip() or request["state"] not in ("failed", "conflict"):
                raise GrowError("retire needs a reason and a failed or conflict request")
            if request["owner"] != self.me:
                touched = {p for sha in request["inputs"] for p in self.input_changed(sha)}
                covered = False
                for ref, sha in self.refs("refs/claims/").items():
                    record = read_record(sha, str(self.repo)) or {}
                    paths = record.get("paths", [])
                    covered |= (ref == f"refs/claims/queue/{name}" or record.get("branch") in request["branches"]
                                or any(p == q or p.startswith(q.rstrip("/") + "/") for p in touched for q in paths))
                named = any(r["state"] == "landed" and re.search(r"(?<![a-z0-9-])" + re.escape(r["name"]) + r"(?![a-z0-9-])", reason)
                            for r in self.records())
                if covered or not (re.search(r"\bthrowaway\b", reason) or named):
                    raise GrowError("foreign retire needs no covering claim and a landed request name or throwaway")
            self.transition(request, "retired", reason)
            return request

    def takeover(self, name: str, session: str | None = None) -> dict:
        with lock(self.state / "admission.lock"):
            request = self.get(name)
            activity = max(request.get("at", 0), *request["stateTimes"].values())
            for _ref, sha in self.refs("refs/claims/").items():
                record = read_record(sha, str(self.repo)) or {}
                if record.get("branch") in request["branches"]:
                    beat = read_record(f"refs/claims/session/{record.get('session')}", str(self.repo)) or {}
                    activity = max(activity, record.get("at", 0), beat.get("at", 0))
                    tip = rev(f"refs/heads/{record['branch']}", str(self.repo))
                    if tip and not self.ancestor(tip, self.main_sha()):
                        stamp = int(git("log", "-1", "--format=%ct", tip, cwd=self.repo).stdout)
                        if stamp <= now() + 300:
                            activity = max(activity, stamp)
            if request["state"] not in STOPPED or now() - activity < self.config["silenceMinutes"] * 60:
                raise GrowError("takeover needs a stopped request quiet for silenceMinutes")
            record = {"by": self.me, "session": common.session_id(session or os.environ.get("GROW_SESSION") or "queue-server"), "at": now(), "name": name,
                      "previous": request["owner"], "branch": f"takeover/{name}/1", "inputs": request["inputs"]}
            claim = make_record(record, self.main_sha(), str(self.repo))
            changes = [(f"refs/claims/queue/{name}", claim, None)]
            changes += [(f"refs/heads/takeover/{name}/{i}", sha, None) for i, sha in enumerate(request["inputs"], 1)]
            self.transaction(changes, self.pins(request))
            request.update(owner=self.me, at=now(), takeover=record)
            self.save(request)
            return request

    def prepare(self) -> list[dict]:
        """Reconcile the active prefix, keeping speculative conflicts blocked until head."""
        main = self.main_sha()
        base = main
        prepared = []
        active = self.records(True)
        for request in active:
            if len(prepared) >= self.config["speculativeDepth"]:
                if request.get("candidate"):
                    request.update(candidate=None, base=None, tree=None, ciExitCode=None)
                self.transition(request, "blocked", "waiting on a request ahead")
                continue
            if not self.pins_match(request) or request.get("policy") != self.policy_identity():
                self.transition(request, "superseded", "pins or queue policy changed; evidence no longer binds")
                continue
            if (self.state / "cancel" / request["name"]).exists() and request["state"] != "promoting":
                self.transition(request, "superseded", "cancelled by its submitter")
                continue
            if request["state"] == "promoting" and request.get("candidate") and self.ancestor(request["candidate"], main):
                self.finish_landing(request)
                continue
            if request.get("base") != base or not request.get("candidate"):
                if request.get("candidate"):
                    request["attempts"].append({"candidate": request["candidate"], "base": request["base"], "reason": "stack reconciled"})
                self.transition(request, "preparing")
                candidate, tree, conflicts = self.build_candidate(request, base)
                if conflicts:
                    request.update(candidate=None, base=base, tree=None, ciExitCode=None)
                    self.transition(request, "conflict" if base == main else "blocked", "merge conflict: " + ", ".join(conflicts))
                    if base == main:
                        continue
                    break
                if tree == git("rev-parse", f"{base}^{{tree}}", cwd=self.repo).stdout.strip():
                    if base == main:
                        self.transition(request, "superseded", "tree already on main")
                        continue
                    self.transition(request, "blocked", "tree already on speculative predecessor")
                    break
                request.update(base=base, candidate=candidate, tree=tree, ciExitCode=None)
                git("update-ref", f"refs/queue/candidates/{request['name']}", candidate, cwd=self.repo)
                self.transition(request, "prepared")
            base = request["candidate"]
            prepared.append(request)
        return prepared

    def promote(self, request: dict) -> bool:
        """Caller holds admission; ref transaction verifies pins, base and candidate together."""
        current = self.get(request["name"])
        if current["state"] in TERMINAL:
            return False
        request = current
        base, candidate = request["base"], request["candidate"]
        if not self.pins_match(request) or request["policy"] != self.policy_identity():
            self.transition(request, "superseded", "pins or policy changed before promotion")
            return False
        if not (request["ciExitCode"] == 0 and self.passed(candidate) and self.passed(base)):
            return False
        if self.main_sha() != base:
            return False
        if (self.state / "cancel" / request["name"]).exists() and request["state"] != "promoting":
            self.transition(request, "superseded", "cancelled by its submitter")
            return False
        self.transition(request, "promoting")
        try:
            self.transaction([("refs/heads/main", candidate, base)],
                             self.pins(request) + [(f"refs/queue/candidates/{request['name']}", candidate)])
        except GrowError:
            return False
        self.finish_landing(request)
        return True

    def finish_landing(self, request: dict) -> None:
        changes = []
        for i, (ref, sha) in enumerate(self.pins(request), 1):
            archive = f"refs/archive/{request['name']}/{i}"
            old_archive = rev(archive, str(self.repo))
            if old_archive != sha:
                changes.append((archive, sha, old_archive))
            if rev(ref, str(self.repo)) == sha:
                changes.append((ref, None, sha))
            marker = f"refs/queue/landed/{sha}"
            if not rev(marker, str(self.repo)):
                changes.append((marker, request["candidate"], None))
        if changes:
            self.transaction(changes)
        if (self.state / "cancel" / request["name"]).exists():
            request["cancelTooLate"] = True
        self.transition(request, "landed")
        self.check_policy_pending(request["candidate"])

    def check_policy_pending(self, sha: str) -> None:
        try:
            changed = self.policy_snapshot(sha) != read_json(self.state / "policy-good.json")
        except GrowError:
            changed = True
        if changed:
            if not (self.state / "policy-pending").exists():
                write_json(self.state / "policy-pending", {"sha": sha, "failures": 0, "next": 0,
                                                          "previous": self.policy_identity()})

    def run_canary(self, sha: str, installed: bool = False) -> bool:
        root = self.installed_root(canary=True) if not installed else None
        if root:
            code = installed_call(root, ["_canary", "--repo", str(self.repo), "--base", sha], quiet=True)
            if code == 75:
                self.stop.set()
            return code == 0
        order = self.next_order()
        request = {"schema": 1, "name": f"policy-canary-{order}", "inputs": [], "branches": [],
                   "order": order, "diagnostic": True, "base": sha, "policy": self.policy_identity(),
                   "stateTimes": {}, "ciExitCode": None}
        def phase(state: str) -> None:
            request["state"] = state
            request["stateTimes"][state] = now()
            write_json(self.state / "canaries" / f"{request['name']}.json", request)
        phase("submitted")
        phase("preparing")
        candidate, _tree, conflicts = self.build_candidate(request, sha)
        if conflicts or self.main_sha() != sha:
            phase("failed")
            return False
        request["candidate"] = candidate
        candidate_ref = f"refs/queue/candidates/{request['name']}"
        self.transaction([(candidate_ref, candidate, None)])
        phase("prepared")
        phase("testing")
        result = self.run_ci(candidate)
        request["ciExitCode"] = result["exitCode"]
        passed = False
        with lock(self.state / "admission.lock"):
            if (request["ciExitCode"] == 0 and self.passed(candidate) and self.passed(sha)
                    and request["policy"] == self.policy_identity() and self.main_sha() == sha):
                phase("promoting")
                try:
                    # Exercise the promotion transaction's leases without landing diagnostic code.
                    self.transaction([(candidate_ref, None, candidate)], [("refs/heads/main", sha)])
                    passed = True
                except GrowError:
                    pass
        phase("complete" if passed else "failed")
        return passed

    def upkeep(self) -> bool:
        pending_path = self.state / "policy-pending"
        pending = read_json(pending_path)
        if not pending:
            return not (self.state / "policy.hold").exists()
        if (self.state / "policy.hold").exists() or now() < pending["next"]:
            return False
        with lock(self.state / "admission.lock"), contextlib.ExitStack() as stack:
            for slot in range(self.config["runnerSlots"]):
                stack.enter_context(lock(self.state / f"runner-{slot}.lock"))
            try:
                snapshot = self.policy_snapshot(pending["sha"])
                self.install(snapshot)
                write_json(self.state / "policy.json", {"sha": pending["sha"], "identity": self.policy_identity()})
            except (GrowError, OSError):
                snapshot = None
        # worker.lock prevents runners starting; CI takes its runner lock itself.
        try:
            # Retest the landed main under the new policy before the no-op canary.
            success = snapshot is not None and self.run_ci(pending["sha"])["exitCode"] == 0 and self.run_canary(pending["sha"])
        except (GrowError, OSError):
            success = False
        with lock(self.state / "admission.lock"), contextlib.ExitStack() as stack:
            for slot in range(self.config["runnerSlots"]):
                stack.enter_context(lock(self.state / f"runner-{slot}.lock"))
            if success:
                write_json(self.state / "policy-good.json", snapshot)
                pending_path.unlink()
                self.config = self.config_at(self.main_sha())
                return True
            pending.update(failures=pending["failures"] + 1, next=now() + self.config["policyRetrySeconds"])
            write_json(pending_path, pending)
            try:
                self.install(read_json(self.state / "policy-good.json", {}))
                write_json(self.state / "policy.json", {"identity": self.policy_identity(), "sha": None})
            except (GrowError, OSError):
                pending["rollbackError"] = "restoring last good policy failed; testing remains stopped"
                write_json(pending_path, pending)
            if pending["failures"] >= 3:
                write_json(self.state / "policy.hold", pending)
            return False

    def prune_archives(self) -> None:
        for request in self.records():
            if request["state"] == "landed" and now() - request["stateTimes"]["landed"] > self.config["archiveDays"] * 86400:
                changes = [(ref, None, sha) for ref, sha in self.refs(f"refs/archive/{request['name']}/").items()]
                if changes:
                    self.transaction(changes)

    def run_once(self) -> dict:
        with lock(self.state / "worker.lock", False) as acquired:
            if not acquired:
                return {"state": "busy"}
            with lock(self.state / "admission.lock"):
                self.recover_intents()
                self.ensure_policy()
                # Complete promotion journals before ordinary policy invalidation/reconciliation.
                for r in self.records(True):
                    if r["state"] == "promoting" and r.get("candidate") and self.ancestor(r["candidate"], self.main_sha()):
                        self.finish_landing(r)
                    elif r["state"] == "promoting":
                        self.promote(r)
                self.check_policy_pending(self.main_sha())
            if not self.upkeep():
                return {"state": "policy.hold" if (self.state / "policy.hold").exists() else "policy-pending"}
            self.prune_archives()
            # Bounded by the requests present at entry; submissions can continue during CI.
            limit = len(self.records(True)) * 3 + 1
            for _ in range(limit):
                if self.stop.is_set():
                    return {"state": "interrupted"}
                with lock(self.state / "admission.lock"):
                    prepared = self.prepare()
                if not prepared:
                    break
                main = self.main_sha()
                if not self.passed(main):
                    result = self.run_ci(main)
                    if result["exitCode"] != 0:
                        with lock(self.state / "admission.lock"):
                            for request in prepared:
                                current = self.get(request["name"])
                                if current["state"] not in TERMINAL:
                                    self.transition(current, "blocked", "main has no passed CI result")
                        break
                batch = []
                with lock(self.state / "admission.lock"):
                    for request in prepared[:self.config["runnerSlots"]]:
                        request = self.get(request["name"])
                        if request["state"] not in TERMINAL:
                            self.transition(request, "testing")
                            batch.append(request)
                with ThreadPoolExecutor(max_workers=self.config["runnerSlots"]) as pool:
                    futures = [pool.submit(self.run_ci, r["candidate"], r["name"], i) for i, r in enumerate(batch)]
                    results = [f.result() for f in futures]
                with lock(self.state / "admission.lock"):
                    for request, result in zip(batch, results):
                        current = self.get(request["name"])
                        if current["state"] in TERMINAL or current.get("candidate") != request["candidate"]:
                            continue
                        current["ciExitCode"] = result["exitCode"]
                        self.save(current)
                        if result["exitCode"] != 0:
                            self.transition(current, "failed", result.get("reason", "candidate CI failed"))
                    # Only the head can promote; a failed head is removed before rebuilding.
                    active = self.records(True)
                    if active and batch and active[0]["name"] == batch[0]["name"]:
                        self.promote(active[0])
                if (self.state / "policy-pending").exists():
                    self.upkeep()
                    break
            if self.stop.is_set():
                return {"state": "interrupted"}
            return {"state": "idle", "requests": self.records()}

    def watch(self, name: str, timeout: float | None = None) -> tuple[int, dict]:
        deadline = monotonic() + (timeout if timeout is not None else self.config["queueWaitMinutes"] * 60)
        while True:
            request = self.get(name)
            if request["state"] in TERMINAL:
                return (0 if request["state"] == "landed" else 1), request
            if monotonic() >= deadline:
                return 75, request
            sleep(min(self.config["pollSeconds"], max(0, deadline - monotonic())))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow queue")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("submit", "status", "cancel", "retire", "takeover", "run-once", "_canary"):
        c = sub.add_parser(name)
        c.add_argument("--repo", required=True)
        if name == "submit":
            c.add_argument("name")
            c.add_argument("inputs", nargs="+")
            c.add_argument("--branches", nargs="+")
            c.add_argument("--owner")
            c.add_argument("--resubmit", action="store_true")
            c.add_argument("--override", action="append", default=[])
        elif name == "status":
            c.add_argument("name", nargs="?")
            c.add_argument("--active", action="store_true")
            c.add_argument("--wait", action="store_true")
            c.add_argument("--timeout", type=float, help="watch deadline in seconds")
        elif name == "_canary":
            c.add_argument("--base", required=True)
        elif name != "run-once":
            c.add_argument("name")
            c.add_argument("--owner", help="calling machine ID over trusted SSH")
            if name == "retire":
                c.add_argument("--reason", required=True)
            if name == "takeover":
                c.add_argument("--session")
        else:
            c.add_argument("--ci-command", nargs=argparse.REMAINDER)
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    previous = None
    previous_int = None
    try:
        q = Queue(args.repo, getattr(args, "ci_command", None))
        if getattr(args, "owner", None):
            q.me = args.owner
        installed = q.installed_root()
        if installed:
            return installed_call(installed, argv)
        if args.command in ("run-once", "_canary"):
            def stop(_signum, _frame):
                q.stop.set()
            previous = signal.signal(signal.SIGTERM, stop)
            previous_int = signal.signal(signal.SIGINT, stop)
        code = 0
        if args.command == "submit":
            result = q.submit(args.name, args.inputs, args.branches, args.owner, args.resubmit, args.override)
        elif args.command == "status":
            if args.wait:
                if not args.name:
                    raise GrowError("--wait requires NAME")
                def interrupted(_signum, _frame):
                    raise KeyboardInterrupt()
                previous = signal.signal(signal.SIGTERM, interrupted)
                code, result = q.watch(args.name, args.timeout)
            else:
                result = q.get(args.name) if args.name else q.records(args.active)
        elif args.command == "run-once":
            result = q.run_once()
            code = 75 if q.stop.is_set() else 0
        elif args.command == "_canary":
            passed = q.run_canary(args.base, installed=True)
            result = {"state": "passed" if passed else "failed"}
            code = 75 if q.stop.is_set() else 0 if passed else 1
        elif args.command == "retire":
            result = q.retire(args.name, args.reason)
        elif args.command == "takeover":
            result = q.takeover(args.name, args.session)
        else:
            result = getattr(q, args.command)(args.name)
        print(json.dumps(result, sort_keys=True))
        return code
    except GrowError as exc:
        return common.fail(f"queue: {exc}", exc.code)
    except KeyboardInterrupt:
        return 75
    except OSError as exc:
        return common.fail(f"queue: host error: {exc.strerror}", 2)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        if previous_int is not None:
            signal.signal(signal.SIGINT, previous_int)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
