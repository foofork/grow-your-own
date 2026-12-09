"""Monitoring: watch, health, attention, CI metrics, failure logs and history (spec/11-monitoring.md).

Usage:
  grow watch [--until-action] [--once]   baseline line, then only action events (debounced)
  grow health                            current health events from queue and host state
  grow attention [--count]               stopped requests, nudges, quiet claims, health lines
  grow history [--days N]                failure history from the CI metrics reports
  grow queue-snapshot --repo PATH        queue host side: JSON facts the client reads over SSH

Sources: "claims" (fetch of claim, hand-off and proof refs and branches), "queue" (queueHost /
queueRepo as in spec 08: `local` reads the bare repository directly, any other host runs
queue-snapshot over SSH) and "items" (main's copy, for idle slots). A part that is not configured
(no queueHost) is left out; a configured source that fails is an error, never an empty view.
Each source gets 3 attempts with a deadline of networkSeconds.

Injection points (replace them in tests or a host integration):
  now(), sleep(s)
  queue_source(ctx) -> dict | None        one attempt; None when no queue is configured
  free_slots(ctx) -> int                  default: resources admission and live agent records
  ready_packages(ctx) -> list[(name, n)]  default: items packages with ready, unclaimed work
  attention_count(root, config, timeout)  drop-in for brief.queue_attention

Local state under <common dir>/grow/:
  watch.json      {"schema": 1, "printed": {key: at}, "seen": {key: at}, "agentItems": {name: [...]}}
  metrics/        one content-free CI/ready report per run (kept for the history)
  failures/       private failed-run logs, head and tail up to 4 M characters, kept failureLogDays
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass

from . import claims, common
from .common import EXIT_HOST, EXIT_OK, EXIT_VERDICT, GrowError, git, rev

now = common.now
sleep = time.sleep

DEFAULTS = {"watchSeconds": 20, "repeatSeconds": 900, "failureLogDays": 14,
            "failurePatterns": [r"^(?:E|ERROR|FAIL|FAILED)\b", r"\bError\b", r"\berror:", r"^Traceback"]}
ATTEMPTS = 3
ATTEMPT_PAUSE = 2
PAUSED_RETRY, PAUSED_TIMES = 30, 60
ACTIVE = {"submitted", "preparing", "prepared", "testing", "promoting", "blocked"}
LONG_STATES = {"testing", "promoting"}
NO_HISTORY_LIMIT = 45 * 60
OTHER_STALL, POLICY_PENDING, WORKER_GONE, IDLE_SLOTS = 300, 25 * 60, 300, 120
LOG_CHARS = 4_000_000
LINE_CHARS = 300
REPORT_LINES = 5


class SourceError(Exception):
    """A source failed; the watcher must show it, never an empty view."""


class Paused(SourceError):
    """A remote agent host is paused or frozen: a wait, not a failure."""


def setting(config: dict, key: str):
    value = config.get(key, DEFAULTS[key])
    env = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
    if env is not None and isinstance(DEFAULTS[key], int):
        return int(env)
    return value


@dataclass
class Event:
    key: str
    text: str


# --- debounce state ------------------------------------------------------------------------

@contextlib.contextmanager
def watch_state(state: pathlib.Path):
    """Read-modify-write of watch.json under a lock shared by every watcher."""
    import fcntl
    with open(state / "watch.lock", "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        path = state / "watch.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("schema") != 1:
                raise ValueError
        except (OSError, ValueError, AttributeError):
            data = {}
        data = {"schema": 1, "printed": data.get("printed", {}), "seen": data.get("seen", {}),
                "agentItems": data.get("agentItems", {})}
        yield data
        atomic_write(path, data)


def atomic_write(path: pathlib.Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, sort_keys=True, separators=(",", ":"))
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def held_for(seen: dict, key: str, t: int, observed: set[str]) -> int:
    """Seconds a condition has held, from the first poll that saw it."""
    observed.add(key)
    seen.setdefault(key, t)
    return t - seen[key]


def debounce(events: list[Event], data: dict, t: int, repeat: int) -> list[Event]:
    fresh = [e for e in events if t - data["printed"].get(e.key, -10 ** 12) >= repeat]
    for e in fresh:
        data["printed"][e.key] = t
    data["printed"] = {k: v for k, v in data["printed"].items() if t - v < max(repeat, 1) * 4}
    return fresh


# --- sources -----------------------------------------------------------------------------------

def with_attempts(fn, *args, timeout: float | None = None):
    """Up to ATTEMPTS tries inside an optional overall deadline. Paused waits up to 60 x 30 s."""
    error: SourceError | None = None
    paused = 0
    attempt = 0
    end = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            return fn(*args)
        except Paused as exc:
            error, paused = exc, paused + 1
            if paused >= PAUSED_TIMES or (end and time.monotonic() >= end):
                raise
            sleep(PAUSED_RETRY)
            continue
        except SourceError as exc:
            error, attempt = exc, attempt + 1
        if attempt >= ATTEMPTS or (end and time.monotonic() + ATTEMPT_PAUSE >= end):
            raise error
        sleep(ATTEMPT_PAUSE)


def claims_source(ctx: claims.Ctx) -> bool:
    if not claims.fetch(ctx, "refs/claims/*", "refs/handoffs/*", "refs/proofs/*", "branches", "main"):
        raise SourceError(f"claims: cannot fetch from {ctx.remote}")
    return True


def queue_source(ctx: claims.Ctx) -> dict | None:
    """One attempt at the queue snapshot. None when no queue is configured (part 08 not adopted)."""
    host, repo = ctx.config.get("queueHost"), ctx.config.get("queueRepo")
    if not host:
        return None
    if not isinstance(repo, str) or not repo:
        raise SourceError("queue: queueHost is set but queueRepo is not")
    if host == "local":
        try:
            return snapshot(pathlib.Path(repo))
        except (GrowError, OSError, ValueError) as exc:
            raise SourceError(f"queue: {exc}") from exc
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", str(host)):
        raise SourceError("queue: invalid queueHost")
    words = ["python3", "grow.py", "queue-snapshot", "--repo", repo]
    try:
        proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "--", host, *[shlex.quote(w) for w in words]],
                              capture_output=True, text=True, timeout=ctx.net, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise SourceError(f"queue: {host} did not answer within {ctx.net:.0f} s") from exc
    except OSError as exc:
        raise SourceError(f"queue: cannot start ssh: {exc}") from exc
    if proc.returncode:
        raise SourceError(f"queue: {host}: {(proc.stderr.strip() or f'exit {proc.returncode}')[:LINE_CHARS]}")
    try:
        value = json.loads(proc.stdout)
        if not isinstance(value, dict) or value.get("schema") != 1:
            raise ValueError
        return value
    except ValueError as exc:
        raise SourceError("queue: invalid snapshot") from exc


def snapshot(repo: pathlib.Path) -> dict:
    """Queue host facts (runs where the bare repository lives). Reads files; changes nothing."""
    state = repo / "grow-queue"
    if not repo.is_dir():
        raise GrowError(f"queue repository {repo} not reachable", EXIT_HOST)
    if git("rev-parse", "--is-bare-repository", cwd=repo, check=False).stdout.strip() != "true":
        raise GrowError(f"{repo} is not a bare repository", EXIT_HOST)
    if not state.is_dir():
        raise GrowError(f"{repo} has no queue state", EXIT_HOST)
    main = rev("refs/heads/main", str(repo))
    requests = []
    for path in sorted((state / "requests").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        requests.append({k: record.get(k) for k in ("name", "state", "inputs", "branches", "order", "owner",
                                                    "reason", "stateTimes", "at")})
    landed_inputs = {sha for r in requests if r["state"] == "landed" for sha in r.get("inputs") or []}
    for r in requests:
        if r["state"] in ("failed", "conflict"):
            r["absorbed"] = bool(r.get("inputs")) and all(
                sha in landed_inputs or rev(f"refs/queue/landed/{sha}", str(repo))
                or (main and git("merge-base", "--is-ancestor", sha, main, cwd=repo, check=False).returncode == 0)
                for sha in r["inputs"])
    tests = sorted((r for r in requests if r["state"] == "landed"), key=lambda r: r["order"] or 0)[-10:]
    history = [r["stateTimes"]["promoting"] - r["stateTimes"]["testing"] for r in tests
               if {"testing", "promoting"} <= set(r.get("stateTimes") or {})]
    pending = None
    if (state / "policy-pending").exists():
        try:
            pending = json.loads((state / "policy-pending").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = {"sha": "unreadable"}
    return {"schema": 1, "at": now(), "requests": requests, "hold": (state / "policy.hold").exists(),
            "policyPending": pending, "workerBusy": _lock_held(state / "worker.lock"), "testSeconds": history}


def _lock_held(path: pathlib.Path) -> bool:
    if not path.exists():
        return False
    import fcntl
    try:
        with open(path, "r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
    except OSError:
        return True                     # unknown: assume the worker is there
    return False


def free_slots(ctx: claims.Ctx) -> int:
    from . import fill, resources
    s = resources.settings(ctx.cwd)
    live = len(fill.live_agents(ctx))
    if live >= s["maxAgents"]:
        return 0
    ok, _reason = resources.fill_admit(ctx, {a.get("name", "") for a in fill.live_agents(ctx)})
    return s["maxAgents"] - live if ok else 0


def ready_packages(ctx: claims.Ctx) -> list[tuple[str, int]]:
    from . import fill, items
    try:
        store = items.main_store(ctx.cwd, ctx.config)
    except GrowError as exc:
        raise SourceError(f"items: {exc}") from exc
    claimed = set(claims.all_claims(ctx))
    held = {i for a in fill.live_agents(ctx) for i in a.get("items", [])}
    result = [(name, len(pkg.ready)) for name, pkg in items.packages(store).items()
              if pkg.ready and not (set(pkg.ready) & (claimed | held))]
    return sorted(result, key=lambda x: (-x[1], x[0]))


# --- health -------------------------------------------------------------------------------------

def health_events(snap: dict | None, slots: int, packages: list[tuple[str, int]], data: dict, t: int,
                  observed: set[str]) -> list[Event]:
    events = []
    seen = data["seen"]
    if snap is not None:
        history = [x for x in snap.get("testSeconds") or [] if isinstance(x, (int, float))][-10:]
        long_limit = int(1.5 * max(history)) if history else NO_HISTORY_LIMIT
        active = [r for r in snap.get("requests", []) if r.get("state") in ACTIVE]
        for r in active:
            state = r["state"]
            since = (r.get("stateTimes") or {}).get(state, r.get("at") or t)
            if state == "blocked" and "request ahead" in (r.get("reason") or ""):
                continue                  # the request ahead carries the stall
            limit = long_limit if state in LONG_STATES else OTHER_STALL
            if t - since >= limit:
                events.append(Event(f"stall:{r['name']}:{state}:{since}",
                                    f"queue stalled: {r['name']} {state} for {(t - since) // 60} min "
                                    f"(limit {limit // 60} min)"))
        pending = snap.get("policyPending")
        if pending:
            key = f"policy-pending:{pending.get('sha')}"
            if held_for(seen, key, t, observed) >= POLICY_PENDING:
                events.append(Event(key, f"queue policy install pending for {(t - seen[key]) // 60} min "
                                         f"({pending.get('failures', 0)} failures)"))
        if snap.get("hold"):
            events.append(Event("hold", "queue hold present: policy.hold refuses submissions and testing"))
        last = max([r.get("at") or 0 for r in active], default=0)
        if active and not snap.get("workerBusy") and t - last >= WORKER_GONE:
            events.append(Event("worker", f"queue worker not running: {len(active)} active request(s), "
                                          f"no progress for {(t - last) // 60} min"))
    if slots > 0 and packages:
        if held_for(seen, "idle-slots", t, observed) >= IDLE_SLOTS:
            names = ", ".join(f"{n} ({k} ready)" for n, k in packages[:3])
            events.append(Event("idle-slots", f"idle slots: {slots} free agent slot(s) for "
                                              f"{(t - seen['idle-slots']) // 60} min while packages are ready: {names}"))
    return events


# --- agent events --------------------------------------------------------------------------------

def agent_records(ctx: claims.Ctx) -> list[dict]:
    folder = ctx.state / "agents"
    records = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(record, dict):
                record.setdefault("name", path.stem)
                records.append(record)
        except (OSError, ValueError):
            continue                       # unreadable: unknown, so not reported as stopped
    return records


def report_tail(record: dict) -> list[str]:
    """The last lines of an agent's report: its log, else its progress note. Shown as data."""
    for candidate in (record.get("log"), str(pathlib.Path(record.get("tree", "")) / ".grow" / "private" / "progress.md")):
        if candidate and os.path.isfile(candidate):
            try:
                with open(candidate, "rb") as handle:
                    handle.seek(max(0, handle.seek(0, 2) - 8192))
                    text = handle.read().decode("utf-8", "replace")
                lines = [x.rstrip()[:LINE_CHARS] for x in text.splitlines() if x.strip()]
                return lines[-REPORT_LINES:]
            except OSError:
                continue
    return []


def changed_files(ctx: claims.Ctx, branch: str) -> set[str]:
    tip = rev(f"refs/remotes/{ctx.remote}/{branch}", ctx.cwd)
    main = rev(ctx.main, ctx.cwd)
    if not tip or not main:
        return set()
    out = git("diff", "--name-only", f"{main}...{tip}", cwd=ctx.cwd, check=False).stdout
    return {x for x in out.splitlines() if x}


def agent_events(ctx: claims.Ctx, data: dict, all_claims: dict) -> list[Event]:
    from .fill import pid_alive
    events = []
    for record in agent_records(ctx):
        name = record["name"]
        if not pid_alive(record.get("pid")):
            tail = report_tail(record)
            events.append(Event(f"stopped:{name}:{record.get('startedAt')}",
                                "\n".join([f"agent stopped: {name}"] + [f"  | {x}" for x in tail])))
        tip = rev(f"refs/remotes/{ctx.remote}/{record.get('branch', name)}", ctx.cwd)
        if tip:
            kind = "proved" if rev(f"refs/proofs/{tip}", ctx.cwd) else \
                "handed off" if rev(f"refs/handoffs/{tip}", ctx.cwd) else None
            if kind:
                events.append(Event(f"ready:{name}:{tip}", f"agent ready: {name} {kind} at {tip[:12]}"))
        items = sorted(set(record.get("items", [])))
        before = data["agentItems"].get(name)
        if before is not None and pid_alive(record.get("pid")):
            added = [i for i in items if i not in before]
            if added:
                events.append(Event(f"queued:{name}:{','.join(added)}",
                                    f"queued items for running agent {name}: {', '.join(added)}"))
        data["agentItems"][name] = items
    live = sorted(all_claims.items())
    files = {cid: changed_files(ctx, rec["branch"]) if rec.get("branch") else set() for cid, (_s, rec) in live}
    for i, (a, (_sa, ra)) in enumerate(live):
        for b, (_sb, rb) in live[i + 1:]:
            paths = sorted({p for p in ra.get("paths", []) for q in rb.get("paths", []) if claims._overlap(p, q)})
            both = sorted(files[a] & files[b])
            if paths or both:
                what = ", ".join((paths + both)[:5])
                events.append(Event(f"overlap:{a}:{b}", f"overlap: claims {a} and {b} touch {what}"))
    for cid, (_sha, rec) in live:
        if rec.get("by") != ctx.me:
            continue
        for n in rec.get("nudges", []):
            if "answer" not in n:
                events.append(Event(f"nudge:{cid}:{n.get('at')}",
                                    f"new unanswered nudge on {cid} from {n.get('by', '?')}: "
                                    f"{str(n.get('note', ''))[:LINE_CHARS]}"))
    return events


# --- one poll ---------------------------------------------------------------------------------------

def gather(ctx: claims.Ctx, timeout: float | None = None, with_items: bool = True) -> dict:
    """Every source, each with bounded attempts. Raises SourceError naming the first failed source."""
    with_attempts(claims_source, ctx, timeout=timeout)
    snap = with_attempts(queue_source, ctx, timeout=timeout)
    slots, packages = 0, []
    if with_items:
        slots = free_slots(ctx)
        if slots > 0:
            packages = with_attempts(ready_packages, ctx, timeout=timeout)
    return {"queue": snap, "slots": slots, "packages": packages, "claims": claims.all_claims(ctx)}


def poll(ctx: claims.Ctx, debounced: bool = True) -> tuple[dict, list[Event]]:
    facts = gather(ctx)
    t = now()
    with watch_state(ctx.state) as data:
        observed: set[str] = set()
        events = agent_events(ctx, data, facts["claims"]) if debounced else []
        events += health_events(facts["queue"], facts["slots"], facts["packages"], data, t, observed)
        for key in [k for k in data["seen"] if k not in observed]:
            del data["seen"][key]                         # the condition cleared
        if debounced:
            events = debounce(events, data, t, int(setting(ctx.config, "repeatSeconds")))
    return facts, events


def watch(ctx: claims.Ctx, until_action: bool = False, once: bool = False) -> int:
    interval = int(setting(ctx.config, "watchSeconds"))
    baseline = False
    while True:
        try:
            facts, events = poll(ctx)
        except SourceError as exc:
            print(f"watch stopped: {exc}", flush=True)
            return EXIT_VERDICT
        if not baseline:
            q = facts["queue"]
            queue = "not configured" if q is None else \
                f"{sum(r.get('state') in ACTIVE for r in q.get('requests', []))} active"
            print(f"watching: {len(agent_records(ctx))} agent(s), {len(facts['claims'])} claim(s), "
                  f"queue {queue}; events follow", flush=True)
            baseline = True
        for event in events:
            print(event.text, flush=True)
        if once or (until_action and events):
            return EXIT_OK
        sleep(interval)


# --- attention ----------------------------------------------------------------------------------------

def _stem(name: str) -> str:
    return re.sub(r"-[0-9a-z]*\d[0-9a-z]*$", "", name)


def attention_lines(ctx: claims.Ctx, timeout: float | None = None) -> list[str]:
    facts = gather(ctx, timeout=timeout)
    lines = []
    snap = facts["queue"]
    if snap is not None:
        requests = sorted(snap.get("requests", []), key=lambda r: r.get("order") or 0)
        for r in requests:
            if r.get("state") not in ("failed", "conflict") or r.get("absorbed"):
                continue
            later = [x["name"] for x in requests if (x.get("order") or 0) > (r.get("order") or 0)
                     and x["name"] != r["name"] and _stem(x["name"]) == _stem(r["name"])]
            hint = f" (later: {', '.join(later)})" if later else ""
            lines.append(f"stopped request {r['name']} {r['state']}: {str(r.get('reason') or '')[:120]}{hint}")
    for cid, (_sha, rec) in sorted(facts["claims"].items()):
        if rec.get("by") == ctx.me and any("answer" not in n for n in rec.get("nudges", [])):
            lines.append(f"nudge on your claim {cid}: answer with claims answer {cid} keep|release")
        elif claims.is_quiet(ctx, rec):
            lines.append(f"quiet claim {cid}: {claims.holder_text(rec)}, last activity "
                         f"{claims.utc(claims.last_activity(ctx, rec))}")
    with watch_state(ctx.state) as data:
        observed = set(data["seen"])                       # attention reads, it does not clear
        lines += [e.text for e in health_events(snap, facts["slots"], facts["packages"], data, now(), observed)]
    return lines


def attention_count(root: pathlib.Path, config: dict, timeout: float) -> int | None:
    """Drop-in for brief.queue_attention: the attention count, or None when a source is unavailable."""
    if timeout <= 0:
        return None
    try:
        ctx = claims.Ctx(str(root))
        ctx.net = min(ctx.net, max(1.0, timeout / ATTEMPTS))
        return len(attention_lines(ctx, timeout=timeout))
    except (SourceError, GrowError):
        return None


# --- CI metrics and failure logs ---------------------------------------------------------------------

def first_error(text: str, patterns: list[str]) -> str:
    compiled = []
    for p in patterns:
        try:
            compiled.append(re.compile(p))
        except re.error:
            continue
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    for line in lines:
        if any(c.search(line) for c in compiled):
            return line[:LINE_CHARS]
    return (lines[0] if lines else "")[:LINE_CHARS]


def bound_log(text: str) -> str:
    if len(text) <= LOG_CHARS:
        return text
    half = LOG_CHARS // 2
    return f"{text[:half]}\n[... {len(text) - LOG_CHARS} characters omitted ...]\n{text[-half:]}"


def store_failure_log(cwd: str | None, name: str, text: str) -> pathlib.Path:
    """Private, outside every checkout: <common>/grow/failures/. Prunes logs past failureLogDays."""
    state = common.state_dir(cwd)
    folder = state / "failures"
    folder.mkdir(parents=True, exist_ok=True)
    days = int(setting(common.load_config(cwd), "failureLogDays"))
    for old in folder.glob("*.log"):
        try:
            if now() - old.stat().st_mtime > days * 86400:
                old.unlink()
        except OSError:
            continue
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", name)[:80]
    path = folder / f"{now()}-{safe}.log"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(bound_log(text))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def write_report(cwd: str | None, report: dict) -> pathlib.Path:
    """Write one bounded, content-free CI or ready report, atomically. Unknown keys are dropped."""
    phases = [{"name": str(p["name"])[:80], "seconds": round(float(p["seconds"]), 1),
               **({"tier": p["tier"]} if p.get("tier") in ("fast", "server") else {})}
              for p in report.get("phases", [])]
    failures = [{"phase": str(f.get("phase", ""))[:80], "command": str(f.get("command", ""))[:120],
                 "exitCode": int(f.get("exitCode", 1)), "firstError": str(f.get("firstError", ""))[:LINE_CHARS],
                 **({"log": f["log"]} if f.get("log") else {})} for f in report.get("failures", [])]
    cache = {k: int((report.get("cache") or {}).get(k, 0)) for k in ("hit", "miss", "bypass")}
    host = report.get("host") or {}
    clean = {"schema": 1, "candidate": str(report.get("candidate", ""))[:64], "at": int(report.get("at") or now()),
             "where": report.get("where") if report.get("where") in ("ci", "local") else "local",
             "phases": phases,
             "slowest": [p["name"] for p in sorted(phases, key=lambda p: -p["seconds"])[:5]],
             "cache": cache, "failures": failures,
             "host": {"cpus": int(host.get("cpus") or os.cpu_count() or 1),
                      "memGiB": round(float(host.get("memGiB") or 0), 1),
                      "load": round(float(host.get("load") or 0), 2)}}
    path = common.state_dir(cwd) / "metrics" / f"{clean['at']}-{clean['candidate'][:12] or 'none'}.json"
    atomic_write(path, clean)
    return path


def record_run(cwd: str | None, candidate: str, phases: list[dict], failures: list[dict],
               cache: dict | None = None, where: str = "local") -> pathlib.Path:
    """One call for ready or CI: store each failure's full output privately, then the report.

    failures: [{"phase", "command", "exitCode", "output"}]; output never enters the report."""
    patterns = list(setting(common.load_config(cwd), "failurePatterns"))
    entries = []
    for f in failures:
        output = f.get("output") or ""
        entry = {k: f.get(k) for k in ("phase", "command", "exitCode")}
        entry["firstError"] = f.get("firstError") or first_error(output, patterns)
        if output:
            entry["log"] = store_failure_log(cwd, f"{candidate[:12]}-{f.get('command', 'run')}", output).name
        entries.append(entry)
    host = {"cpus": os.cpu_count() or 1, "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else 0}
    return write_report(cwd, {"candidate": candidate, "phases": phases, "failures": entries,
                              "cache": cache or {}, "host": host, "where": where})


def history(cwd: str | None, days: int) -> list[str]:
    folder = common.state_dir(cwd) / "metrics"
    cutoff = now() - days * 86400
    reports = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
            if r.get("schema") == 1 and int(r.get("at", 0)) >= cutoff:
                reports.append(r)
        except (OSError, ValueError):
            continue
    fast = fast_checks(cwd)
    by_check: dict[str, int] = {}
    by_error: dict[str, int] = {}
    failed_seconds = 0.0
    catchable = 0
    ci_failed = 0
    for r in reports:
        if not r.get("failures"):
            continue
        if r.get("where") == "ci":
            ci_failed += 1
            failed_seconds += sum(p.get("seconds", 0) for p in r.get("phases", [])
                                  if p.get("tier", "server") == "server")
        for f in r["failures"]:
            label = f"{f.get('phase')}: {f.get('command')}"
            by_check[label] = by_check.get(label, 0) + 1
            by_error[f.get("firstError", "")[:120]] = by_error.get(f.get("firstError", "")[:120], 0) + 1
            if r.get("where") == "ci" and f.get("command", "").split(":", 1)[0] in fast:
                catchable += 1
    lines = [f"history: {len(reports)} report(s) in {days} day(s), "
             f"{sum(bool(r.get('failures')) for r in reports)} with failures"]
    lines += ["fails most:"] + [f"  {n} x {k}" for k, n in sorted(by_check.items(), key=lambda x: -x[1])[:10]]
    lines += ["first errors:"] + [f"  {n} x {k}" for k, n in sorted(by_error.items(), key=lambda x: -x[1])[:5]]
    lines.append(f"failed CI runs: {ci_failed}, {failed_seconds / 60 / max(1, days):.1f} server minutes per day")
    lines.append(f"CI failures a local fast tier would have caught: {catchable}")
    return lines


def fast_checks(cwd: str | None) -> set[str]:
    try:
        data = json.loads((common.toplevel(cwd) / ".grow" / "checks.json").read_text(encoding="utf-8"))
        checks = data.get("checks", data) if isinstance(data, dict) else data
        return {c["id"] for c in checks if isinstance(c, dict) and c.get("tier", "fast") == "fast" and "id" in c}
    except (OSError, ValueError, GrowError, TypeError):
        return set()


# --- commands -------------------------------------------------------------------------------------------

def main(argv: list[str], cwd: str | None = None) -> int:
    p = argparse.ArgumentParser(prog="grow monitor")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("watch")
    c.add_argument("--until-action", action="store_true")
    c.add_argument("--once", action="store_true", help="one poll (for a timer)")
    sub.add_parser("health")
    c = sub.add_parser("attention")
    c.add_argument("--count", action="store_true")
    c = sub.add_parser("history")
    c.add_argument("--days", type=int, default=14)
    c = sub.add_parser("queue-snapshot")
    c.add_argument("--repo", required=True)
    a = p.parse_args(argv)
    try:
        if a.command == "queue-snapshot":
            print(json.dumps(snapshot(pathlib.Path(a.repo)), sort_keys=True))
            return EXIT_OK
        if a.command == "history":
            print("\n".join(history(cwd, a.days)))
            return EXIT_OK
        ctx = claims.Ctx(cwd)
        if a.command == "watch":
            return watch(ctx, a.until_action, a.once)
        if a.command == "health":
            _facts, events = poll(ctx, debounced=False)
            print("\n".join(e.text for e in events) if events else "health: no events")
            return EXIT_OK
        lines = attention_lines(ctx)
        print(len(lines) if a.count else ("\n".join(lines) if lines else "attention: nothing"))
        return EXIT_OK
    except SourceError as exc:
        return common.fail(f"{a.command}: unavailable: {exc}", EXIT_HOST)
    except GrowError as exc:
        return common.fail(f"{a.command}: {exc}", exc.code)


def main_watch(argv: list[str]) -> int:
    return main(["watch", *argv])


def main_health(argv: list[str]) -> int:
    return main(["health", *argv])


def main_attention(argv: list[str]) -> int:
    return main(["attention", *argv])


def main_history(argv: list[str]) -> int:
    return main(["history", *argv])


def main_snapshot(argv: list[str]) -> int:
    return main(["queue-snapshot", *argv])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
