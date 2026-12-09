"""Claims: who owns which piece of work, as git record refs (spec/04-claims.md).

Usage: grow claims <claim|release|list|heartbeat|nudge|answer|takeover|transfer|adopt|whoami> ...

Injection points (patch them in tests or replace them in a host integration):
  now()                     -> int Unix seconds; every time decision reads it.
  presence(machine, cwd)    -> dict | None. {"reachable": bool, "agent": bool, "ship": bool}
                               from notices (spec 09). None means unknown: the holder then counts
                               as live only if its claim is not quiet, and unknown reachability
                               counts as unreachable for the unpushed-work rule (fail closed).
  queue_uses_branch(branch, cwd) -> bool | None. True when a live queue request uses the branch,
                               None when queue status is unavailable (fails closed: live).
                               The default reports False: no queue (spec 08) is configured.

Local state under <common dir>/grow/:
  held/<session>.json       the claim IDs this session holds (the heartbeat marker)
  heartbeat/<session>.json  {"at": ...} of the last heartbeat this session pushed
  claims-fetch.json         {"at": ...} of the last `list` fetch (list cache)
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
import time

from . import common
from .common import EXIT_HOST, EXIT_OK, EXIT_VERDICT, GrowError, git, make_record, read_record, rev

now = common.now


def presence(machine: str, cwd: str | None = None) -> dict | None:
    """Reachability from the notices inbox (part 09), or None when unknown.

    The inbox is trusted only while the receiver keeps writing it (graceSeconds, default 600)."""
    try:
        path = common.state_dir(cwd) / "notices" / "inbox.json"
        if now() - path.stat().st_mtime > int(common.load_config(cwd).get("graceSeconds", 600)):
            return None
        seen = json.loads(path.read_text(encoding="utf-8")).get("presence", {}).get(machine)
    except (OSError, ValueError, GrowError):
        return None
    return {"reachable": seen["reachable"] is True} if isinstance(seen, dict) else None


def queue_uses_branch(branch: str, cwd: str | None = None) -> bool | None:
    """True when an active queue request uses the branch; None when the queue can't be asked.

    No queueHost means the queue (part 08) isn't adopted, so nothing can be using the branch."""
    config = common.load_config(cwd)
    host, repo = config.get("queueHost"), config.get("queueRepo")
    if not host:
        return False
    try:
        if host == "local":
            from . import queue
            records = queue.Queue(common.toplevel(cwd) / repo).records(True)
        else:
            proc = subprocess.run(["ssh", "--", host, "python3", "grow.py", "queue", "status", "--active",
                                   "--repo", repo], capture_output=True, text=True,
                                  timeout=float(config["networkSeconds"]))
            if proc.returncode:
                return None
            records = json.loads(proc.stdout)
        return any(branch in r.get("branches", []) for r in records)
    except (OSError, ValueError, TypeError, GrowError, subprocess.SubprocessError):
        return None


ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED = {"session", "queue"}
BUSY_RE = re.compile(r"Unable to create '[^']*\.lock'|cannot lock ref[^\n]*(File exists|unable to create)"
                     r"|another git process", re.IGNORECASE)
LIST_FETCH_SECONDS = 3
FUTURE_SLACK = 300
PRUNE_SECONDS = 24 * 3600


def utc(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ts))


class Ctx:
    def __init__(self, cwd: str | None = None, session: str | None = None):
        self.cwd = cwd
        self.config = common.load_config(cwd)
        self.remote = self.config["remote"]
        self.main = f"refs/remotes/{self.remote}/{self.config['mainBranch']}"
        self.net = float(self.config["networkSeconds"])
        self.silence = int(self.config["silenceMinutes"]) * 60
        self.locks = set(self.config["lockClaims"])
        self.me = common.machine_id(self.config)
        self.session = common.session_id(session, cwd)
        self.state = common.state_dir(cwd)


# --- network ------------------------------------------------------------------

def _net(ctx: Ctx, *args: str, timeout: float | None = None):
    """One network git call with a deadline, retried once if the remote reports a busy ref lock."""
    for attempt in (1, 2):
        proc = git(*args, cwd=ctx.cwd, check=False, timeout=timeout or ctx.net)
        if proc.returncode == 0 or attempt == 2 or not BUSY_RE.search(proc.stderr):
            return proc


def fetch(ctx: Ctx, *patterns: str, timeout: float | None = None) -> bool:
    """Mirror ref patterns. 'branches' and 'main' map remote branches to remote-tracking refs."""
    specs = []
    for p in patterns:
        if p == "branches":
            specs.append(f"+refs/heads/*:refs/remotes/{ctx.remote}/*")
        elif p == "main":
            specs.append(f"+refs/heads/{ctx.config['mainBranch']}:{ctx.main}")
        else:
            specs.append(f"+{p}:{p}")
    return _net(ctx, "fetch", "--quiet", "--prune", ctx.remote, *specs, timeout=timeout).returncode == 0


def push(ctx: Ctx, changes: list[tuple[str, str | None, str]]) -> bool:
    """Leased pushes. Each change is (ref, new sha or None to delete, expected sha or '' for absent)."""
    args = ["push", "--porcelain"]
    if len(changes) > 1:
        args.append("--atomic")
    args += [f"--force-with-lease={ref}:{old}" for ref, _new, old in changes]
    args.append(ctx.remote)
    args += [f"{new}:{ref}" if new else f":{ref}" for ref, new, _old in changes]
    if _net(ctx, *args).returncode:
        return False
    for ref, new, _old in changes:  # keep the local mirror equal to what the remote now holds
        git("update-ref", *([ref, new] if new else ["-d", ref]), cwd=ctx.cwd)
    return True


def main_sha(ctx: Ctx, refresh: bool = False) -> str:
    if refresh or not rev(ctx.main, ctx.cwd):
        fetch(ctx, "main")
    sha = rev(ctx.main, ctx.cwd)
    if not sha:
        raise GrowError(f"cannot read {ctx.main}; is the remote reachable?", EXIT_HOST)
    return sha


# --- records ---------------------------------------------------------------------

def claim_ref(claim_id: str) -> str:
    return f"refs/claims/{claim_id}"


def beat_ref(session: str) -> str:
    return f"refs/claims/session/{session}"


def read_beat(ctx: Ctx, session: str | None) -> dict | None:
    return read_record(beat_ref(session), ctx.cwd) if session else None


def read_claim(ctx: Ctx, claim_id: str) -> tuple[str | None, dict | None]:
    sha = rev(claim_ref(claim_id), ctx.cwd)
    return sha, (read_record(sha, ctx.cwd) if sha else None)


def all_claims(ctx: Ctx) -> dict[str, tuple[str, dict]]:
    out = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/claims/", cwd=ctx.cwd).stdout
    claims = {}
    for line in out.splitlines():
        ref, sha = line.split()
        name = ref[len("refs/claims/"):]
        if name.startswith("session/"):
            continue
        claims[name] = (sha, read_record(sha, ctx.cwd) or {})
    return claims


def write(ctx: Ctx, claim_id: str, record: dict, expected: str) -> bool:
    sha = make_record(record, main_sha(ctx), ctx.cwd)
    return push(ctx, [(claim_ref(claim_id), sha, expected)])


def holder_text(record: dict) -> str:
    return f"{record.get('by', '?')} (session {record.get('session', '?')}, since {record.get('since', '?')})"


def validate_id(claim_id: str) -> None:
    if not ID_RE.match(claim_id) or ".." in claim_id or claim_id.endswith(".lock") or claim_id in RESERVED:
        raise GrowError(f"invalid claim ID: {claim_id!r}")


# --- local markers -------------------------------------------------------------------

def _held_path(ctx: Ctx, session: str) -> pathlib.Path:
    return ctx.state / "held" / f"{session}.json"


def held(ctx: Ctx, session: str) -> list[str]:
    path = _held_path(ctx, session)
    return json.loads(path.read_text()) if path.exists() else []


def mark(ctx: Ctx, session: str, claim_id: str, holding: bool) -> None:
    ids = [x for x in held(ctx, session) if x != claim_id] + ([claim_id] if holding else [])
    path = _held_path(ctx, session)
    if ids:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(ids)))
    elif path.exists():
        path.unlink()


# --- liveness and state ---------------------------------------------------------------

def _contained(ctx: Ctx, sha: str) -> bool:
    main = rev(ctx.main, ctx.cwd)
    return bool(main) and git("merge-base", "--is-ancestor", sha, main, cwd=ctx.cwd, check=False).returncode == 0


def branch_tip(ctx: Ctx, branch: str | None) -> str | None:
    return rev(f"refs/remotes/{ctx.remote}/{branch}", ctx.cwd) if branch else None


def last_activity(ctx: Ctx, record: dict) -> int:
    times = [int(record.get("at", 0))]
    beat = read_beat(ctx, record.get("session"))
    if beat:
        times.append(int(beat.get("at", 0)))
    tip = branch_tip(ctx, record.get("branch"))
    if tip and not _contained(ctx, tip):
        committed = int(git("log", "-1", "--format=%ct", tip, cwd=ctx.cwd).stdout.strip())
        if committed <= now() + FUTURE_SLACK:
            times.append(committed)
    return max(times)


def is_quiet(ctx: Ctx, record: dict) -> bool:
    return now() - last_activity(ctx, record) >= ctx.silence


def claim_state(record: dict, cwd: str | None = None) -> str:
    """'ready' (proof at the pushed tip), 'handed off' (hand-off at the tip) or 'working'."""
    ctx = Ctx(cwd)
    tip = branch_tip(ctx, record.get("branch"))
    if not tip:
        return "working"
    for kind, state in (("proofs", "ready"), ("handoffs", "handed off")):
        ref = f"refs/{kind}/{tip}"
        if rev(ref, cwd) and rev(ref + "^", cwd) == tip:
            return state
    return "working"


def dependencies_satisfied(record: dict, cwd: str | None = None) -> list[str]:
    """The `after` entries main does not contain yet. Reads local refs only; fetch first.

    An entry is satisfied when main contains: the branch of the live claim with that ID, a
    branch of that name, or (for migration-<n>) a file in migrationsDir whose leading number is n.
    A released claim whose branch is unknown is unsatisfied (fail closed).
    """
    ctx = Ctx(cwd)
    unsatisfied = []
    for entry in record.get("after", []):
        if not _dependency_landed(ctx, entry):
            unsatisfied.append(entry)
    return unsatisfied


def _dependency_landed(ctx: Ctx, entry: str) -> bool:
    m = re.fullmatch(r"migration-(\d+)", entry)
    if m:
        folder = ctx.config.get("migrationsDir", "migrations").rstrip("/")
        names = git("ls-tree", "--name-only", f"{ctx.main}:{folder}", cwd=ctx.cwd, check=False).stdout.split()
        numbers = [re.match(r"\d+", n) for n in names]
        return any(x and int(x.group()) == int(m.group(1)) for x in numbers)
    _sha, claim = read_claim(ctx, entry) if ID_RE.match(entry) else (None, None)
    candidates = [claim["branch"]] if claim and claim.get("branch") else [entry]
    for branch in candidates:
        tip = branch_tip(ctx, branch)
        if tip and (_contained(ctx, tip) or rev(f"refs/queue/landed/{tip}", ctx.cwd)):
            return True
    return False


def item_closed_on_main(ctx: Ctx, claim_id: str) -> bool:
    work = ctx.config.get("workDir", "work/").rstrip("/")
    return git("cat-file", "-e", f"{ctx.main}:{work}/closed/{claim_id}.md", cwd=ctx.cwd, check=False).returncode == 0


def _overlap(a: str, b: str) -> bool:
    a, b = a.strip("/"), b.strip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


# --- commands ---------------------------------------------------------------------------

def cmd_claim(ctx: Ctx, a) -> int:
    validate_id(a.id)
    fetch(ctx, "refs/claims/*", "branches")
    main_sha(ctx)
    if item_closed_on_main(ctx, a.id):
        raise GrowError(f"work item {a.id} is closed on main")
    sha, existing = read_claim(ctx, a.id)
    if existing:
        if existing.get("by") == ctx.me and existing.get("session") == ctx.session:
            mark(ctx, ctx.session, a.id, True)
            print(f"{a.id} is already yours")
            return EXIT_OK
        raise GrowError(f"{a.id} is held by {holder_text(existing)}")
    for other, (_s, rec) in all_claims(ctx).items():
        shared = [p for p in a.paths for q in rec.get("paths", []) if _overlap(p, q)]
        if shared and not is_quiet(ctx, rec):
            print(f"warning: paths {', '.join(sorted(set(shared)))} overlap live claim {other}", file=sys.stderr)
    t = now()
    record = {"by": ctx.me, "session": ctx.session, "branch": a.branch, "note": a.note, "since": utc(t),
              "at": t, "paths": a.paths, "after": a.after, "orchestrator": ctx.me, "nudges": []}
    if a.bundle:
        record["bundle"] = a.bundle
    if a.position is not None:
        if a.position < 1:
            raise GrowError("--position must be 1 or more")
        record["position"] = a.position
    if not write(ctx, a.id, record, ""):
        fetch(ctx, claim_ref(a.id))
        _s, holder = read_claim(ctx, a.id)
        raise GrowError(f"{a.id} is held by {holder_text(holder) if holder else 'another writer'}")
    mark(ctx, ctx.session, a.id, True)
    print(f"claimed {a.id}")
    return EXIT_OK


def _fresh(ctx: Ctx, claim_id: str) -> tuple[str, dict]:
    validate_id(claim_id)
    fetch(ctx, "refs/claims/*", "branches", "refs/handoffs/*", "refs/proofs/*")
    sha, record = read_claim(ctx, claim_id)
    if not record:
        raise GrowError(f"no claim {claim_id}")
    return sha, record


def cmd_release(ctx: Ctx, a) -> int:
    sha, record = _fresh(ctx, a.id)
    if not push(ctx, [(claim_ref(a.id), None, sha)]):
        raise GrowError(f"{a.id} changed while releasing; run release again")
    mark(ctx, record.get("session", ctx.session), a.id, False)
    print(f"released {a.id}")
    return EXIT_OK


def cmd_list(ctx: Ctx, a) -> int:
    cache = ctx.state / "claims-fetch.json"
    last = json.loads(cache.read_text())["at"] if cache.exists() else 0
    if a.refresh or now() - last >= int(ctx.config["claimListCacheSeconds"]):
        deadline = min(LIST_FETCH_SECONDS, ctx.net)
        if fetch(ctx, "refs/claims/*", "branches", "refs/handoffs/*", "refs/proofs/*", timeout=deadline):
            cache.write_text(json.dumps({"at": now()}))
        else:
            print("warning: fetch failed; showing the last fetched claims", file=sys.stderr)
    for claim_id, (_sha, rec) in sorted(all_claims(ctx).items()):
        lock = claim_id in ctx.locks
        state = "lock" if lock else claim_state(rec, ctx.cwd)
        last_seen = last_activity(ctx, rec)
        liveness = "quiet" if now() - last_seen >= ctx.silence else "live"
        print("\t".join([claim_id, rec.get("by", "?"), rec.get("session", "?"), rec.get("branch") or "-",
                         state, liveness, utc(last_seen), rec.get("note", "")]))
    return EXIT_OK


def _local_work(ctx: Ctx) -> dict:
    """What this checkout has that the remote lacks: uncommitted files, unpushed commits."""
    dirty = bool(git("status", "--porcelain", cwd=ctx.cwd).stdout.strip())
    head = rev("HEAD", ctx.cwd)
    branch = git("branch", "--show-current", cwd=ctx.cwd, check=False).stdout.strip()
    upstream = branch_tip(ctx, branch) or rev(ctx.main, ctx.cwd)
    unpushed = bool(head and upstream and git("rev-list", "--count", f"{upstream}..{head}",
                                              cwd=ctx.cwd).stdout.strip() != "0")
    return {"dirty": dirty, "unpushed": unpushed}


def cmd_heartbeat(ctx: Ctx, a) -> int:
    if not held(ctx, ctx.session):
        return EXIT_OK
    stamp = ctx.state / "heartbeat" / f"{ctx.session}.json"
    t = now()
    if stamp.exists() and t - json.loads(stamp.read_text())["at"] < int(ctx.config["heartbeatSeconds"]):
        return EXIT_OK
    fetch(ctx, "refs/claims/*")
    record = {"session": ctx.session, "by": ctx.me, "at": t, **_local_work(ctx)}
    old = rev(beat_ref(ctx.session), ctx.cwd) or ""
    if not push(ctx, [(beat_ref(ctx.session), make_record(record, main_sha(ctx), ctx.cwd), old)]):
        return common.fail("heartbeat push failed", EXIT_HOST) if not a.hook else EXIT_OK
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(json.dumps({"at": t}))
    _prune_heartbeats(ctx, t)
    return EXIT_OK


def _prune_heartbeats(ctx: Ctx, t: int) -> None:
    holding = {rec.get("session") for _s, rec in all_claims(ctx).values()}
    out = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/claims/session/", cwd=ctx.cwd).stdout
    for line in out.splitlines():
        ref, sha = line.split()
        session = ref.rsplit("/", 1)[1]
        beat = read_record(sha, ctx.cwd) or {}
        if session != ctx.session and session not in holding and t - int(beat.get("at", 0)) > PRUNE_SECONDS:
            push(ctx, [(ref, None, sha)])


def cmd_nudge(ctx: Ctx, a) -> int:
    sha, record = _fresh(ctx, a.id)
    if record.get("by") == ctx.me and record.get("session") == ctx.session:
        raise GrowError(f"{a.id} is your own claim")
    record.setdefault("nudges", []).append({"at": now(), "by": ctx.me, "session": ctx.session, "note": a.note})
    if not write(ctx, a.id, record, sha):
        raise GrowError(f"{a.id} changed while nudging; run nudge again")
    print(f"nudged {a.id}; held by {holder_text(record)}")
    return EXIT_OK


def cmd_answer(ctx: Ctx, a) -> int:
    sha, record = _fresh(ctx, a.id)
    if record.get("by") != ctx.me:
        raise GrowError(f"only the holder machine answers; {a.id} is held by {holder_text(record)}")
    nudges = record.get("nudges", [])
    if not nudges:
        raise GrowError(f"{a.id} has no nudge to answer")
    if a.answer == "release":
        if not push(ctx, [(claim_ref(a.id), None, sha)]):
            raise GrowError(f"{a.id} changed while answering; run answer again")
        mark(ctx, record.get("session", ctx.session), a.id, False)
        print(f"answered release; released {a.id}")
        return EXIT_OK
    t = now()
    nudges[-1].update({"answer": "keep", "answeredAt": t, **({"answerNote": a.note} if a.note else {})})
    record["at"] = t
    if not write(ctx, a.id, record, sha):
        raise GrowError(f"{a.id} changed while answering; run answer again")
    print(f"answered keep on {a.id}")
    return EXIT_OK


def nudge_window(record: dict, t: int, silence: int) -> tuple[int | None, bool]:
    """(time of the latest keep answer, whether a nudge newer than it is unanswered for silence)."""
    nudges = record.get("nudges", [])
    last_keep = max((n.get("answeredAt", 0) for n in nudges if n.get("answer") == "keep"), default=None)
    aged = any("answer" not in n and (last_keep is None or n["at"] > last_keep) and t - n["at"] >= silence
               for n in nudges)
    return last_keep, aged


def verdict(ctx: Ctx, claim_id: str, record: dict, tip_before: str | None) -> str:
    """Return free/ship/resume, or raise GrowError (exit 1) naming why the claim is live."""
    t = now()
    last_keep, aged = nudge_window(record, t, ctx.silence)
    minutes = ctx.silence // 60
    if claim_id in ctx.locks and not aged:
        raise GrowError(f"{claim_id} is a lock; only a nudge unanswered for {minutes} min frees it")
    if last_keep is not None and not aged:
        raise GrowError(f"{claim_id}: holder answered keep at {utc(last_keep)}; "
                        f"nudge again and wait {minutes} min")
    branch = record.get("branch")
    tip = branch_tip(ctx, branch)
    beat = read_beat(ctx, record.get("session"))
    seen = presence(record.get("by", ""), ctx.cwd)
    if branch:
        queue = queue_uses_branch(branch, ctx.cwd)
        if queue is None:
            raise GrowError(f"{claim_id}: queue status unavailable; treating the claim as live")
        if queue:
            raise GrowError(f"{claim_id}: a live queue request uses {branch}")
    if tip_before and tip != tip_before:
        raise GrowError(f"{claim_id}: {branch} moved since the last fetch; the holder is active")
    if not aged:
        if not is_quiet(ctx, record):
            raise GrowError(f"{claim_id} is live: last activity {utc(last_activity(ctx, record))}; "
                            f"nudge it first")
        if seen and (seen.get("agent") or seen.get("ship")):
            raise GrowError(f"{claim_id}: holder machine reports a live agent or ship; nudge it first")
    if beat and (beat.get("dirty") or beat.get("unpushed")) \
            and not (seen and seen.get("reachable")):
        raise GrowError(f"{claim_id}: holder {record.get('by')} is not known to be reachable and its last "
                        "heartbeat reported unpushed or dirty work; the owner must decide")
    if not tip or _contained(ctx, tip):
        return "free"
    return "ship" if claim_state(record, ctx.cwd) != "working" else "resume"


def cmd_takeover(ctx: Ctx, a) -> int:
    validate_id(a.id)
    _s, before = read_claim(ctx, a.id)
    tip_before = branch_tip(ctx, before.get("branch")) if before else None
    sha, record = _fresh(ctx, a.id)
    if record.get("by") == ctx.me and record.get("session") == ctx.session:
        raise GrowError(f"{a.id} is already yours")
    result = verdict(ctx, a.id, record, tip_before)
    t = now()
    taken = {k: v for k, v in record.items() if k not in ("previous", "reason", "previousSince")}
    taken.update({"by": ctx.me, "session": ctx.session, "since": utc(t), "at": t, "nudges": [],
                  "previous": record.get("by"), "reason": a.note, "previousSince": record.get("since")})
    if not write(ctx, a.id, taken, sha):
        raise GrowError(f"{a.id} changed during takeover; run it again")
    mark(ctx, ctx.session, a.id, True)
    _note_item(ctx, a.id, f"taken over from {record.get('by')} ({result}): {a.note}")
    print(f"took over {a.id}: verdict {result}")
    return EXIT_OK


def _note_item(ctx: Ctx, claim_id: str, text: str) -> None:
    work = ctx.config.get("workDir", "work/").rstrip("/")
    path = common.toplevel(ctx.cwd) / work / "open" / f"{claim_id}.md"
    if path.exists():
        body = path.read_text(encoding="utf-8")
        sep = "" if body.endswith("\n") else "\n"
        path.write_text(f"{body}{sep}- {time.strftime('%Y-%m-%d', time.gmtime(now()))}: {text}\n",
                        encoding="utf-8")
        print(f"noted in {path.relative_to(common.toplevel(ctx.cwd))} (uncommitted)")


def cmd_transfer(ctx: Ctx, a) -> int:
    sha, record = _fresh(ctx, a.id)
    if a.id in ctx.locks:
        raise GrowError(f"{a.id} is a lock and cannot be transferred")
    if ctx.me not in (record.get("by"), record.get("orchestrator")):
        raise GrowError(f"only the holder or orchestrator transfers {a.id}; held by {holder_text(record)}")
    target = common.session_id(a.to, ctx.cwd)
    beat = read_beat(ctx, target)
    old = record.get("session", "")
    record.update({"session": target, "by": (beat or {}).get("by", record.get("by")), "at": now(), "reason": a.note})
    if not write(ctx, a.id, record, sha):
        raise GrowError(f"{a.id} changed during transfer; run it again")
    mark(ctx, old, a.id, False)
    mark(ctx, target, a.id, True)
    print(f"transferred {a.id} to {target}")
    return EXIT_OK


def cmd_adopt(ctx: Ctx, a) -> int:
    old = common.session_id(a.from_, ctx.cwd)
    fetch(ctx, "refs/claims/*")
    t = now()
    changes, ids = [], []
    for claim_id, (sha, rec) in sorted(all_claims(ctx).items()):
        if rec.get("by") == ctx.me and rec.get("session") == old and claim_id not in ctx.locks:
            rec.update({"session": ctx.session, "at": t})
            changes.append((claim_ref(claim_id), make_record(rec, main_sha(ctx), ctx.cwd), sha))
            ids.append(claim_id)
    if not changes:
        print(f"no claims of this machine under session {old}")
        return EXIT_OK
    if not push(ctx, changes):
        raise GrowError("claims changed during adopt; nothing moved; run it again")
    for claim_id in ids:
        mark(ctx, old, claim_id, False)
        mark(ctx, ctx.session, claim_id, True)
    print(f"adopted {', '.join(ids)} from {old}")
    return EXIT_OK


def cmd_whoami(ctx: Ctx, a) -> int:
    ref = f"refs/machines/{ctx.me}"
    fetch(ctx, ref, timeout=min(LIST_FETCH_SECONDS, ctx.net))
    machine = read_record(ref, ctx.cwd) if rev(ref, ctx.cwd) else None
    print(f"machine {ctx.me}\nnickname {(machine or {}).get('nickname', '-')}\nsession {ctx.session}")
    return EXIT_OK


# --- entry point ----------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow claims")
    p.add_argument("--session")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("claim")
    c.add_argument("id")
    c.add_argument("--branch", required=True)
    c.add_argument("--note", required=True)
    c.add_argument("--paths", nargs="*", default=[])
    c.add_argument("--after", nargs="*", default=[])
    c.add_argument("--bundle")
    c.add_argument("--position", type=int)
    sub.add_parser("release").add_argument("id")
    sub.add_parser("list").add_argument("--refresh", action="store_true")
    sub.add_parser("heartbeat").add_argument("--hook", action="store_true")
    n = sub.add_parser("nudge")
    n.add_argument("id")
    n.add_argument("--note", required=True)
    an = sub.add_parser("answer")
    an.add_argument("id")
    an.add_argument("answer", choices=["keep", "release"])
    an.add_argument("--note")
    t = sub.add_parser("takeover")
    t.add_argument("id")
    t.add_argument("--note", required=True)
    tr = sub.add_parser("transfer")
    tr.add_argument("id")
    tr.add_argument("--to", required=True)
    tr.add_argument("--note", required=True)
    sub.add_parser("adopt").add_argument("--from", dest="from_", required=True)
    sub.add_parser("whoami")
    return p


COMMANDS = {"claim": cmd_claim, "release": cmd_release, "list": cmd_list, "heartbeat": cmd_heartbeat,
            "nudge": cmd_nudge, "answer": cmd_answer, "takeover": cmd_takeover, "transfer": cmd_transfer,
            "adopt": cmd_adopt, "whoami": cmd_whoami}


def main(argv: list[str], cwd: str | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return COMMANDS[args.command](Ctx(cwd, args.session), args)
    except GrowError as exc:
        if args.command == "heartbeat" and args.hook:
            return EXIT_OK  # a hook never blocks the agent's step
        return common.fail(str(exc), exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
