"""Machines: one record ref per machine, refs/machines/<id> (spec/09-machines-and-notices.md#identity).

Usage: grow machines <register|list|heartbeat|resolve|lanes|can> ...

  register [--nickname N] [--capabilities C ...] [--alias A ...]
                     Push this machine's record once (first writer wins, up to 3 tries).
                     A local marker makes later runs a no-op. Prints the nickname.
  list               Every registered machine. Flags a cloned machine (same ID, other hostHash).
  heartbeat          Idempotent re-assert for hooks: registers if missing, refreshes platform,
                     profile and capabilities when they changed (leased update), reports a clone.
                     Liveness itself comes from notice-stream beats (spec 09 presence), so the
                     record is not rewritten on every call.
  resolve NAME       ID first, then nickname, then aliases. Ambiguous: exit 1. Unknown: printed
                     as typed with a warning on stderr.
  lanes              Capability -> machines that have it.
  can CAPABILITY     Exit 0 when this host has the capability (record or `capabilities` setting).

Record (sorted compact JSON, empty tree, parent = current main):
  {"nickname", "aliases", "platform", "capabilities", "hostHash", "profile", "since"}
The hostname is never stored: hostHash = sha256("<repoSalt>-host:" + hostname)[:12].

Local state under <common dir>/grow/:
  machine.json       {"id", "hostHash", "nickname"}: the registration marker
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import socket
import sys

from . import claims, common
from .common import EXIT_OK, EXIT_VERDICT, GrowError, make_record, read_record, rev

NICK_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CAP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PREFIX = "refs/machines/"
TRIES = 3


def hostname() -> str:
    return socket.gethostname()


def host_hash(salt: str, name: str | None = None) -> str:
    return hashlib.sha256(f"{salt}-host:{name if name is not None else hostname()}".encode()).hexdigest()[:12]


def platform_name() -> str:
    return {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(platform.system(), "other")


def _is_vm() -> bool:
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as handle:
            return any(line.startswith("flags") and " hypervisor" in line for line in handle)
    except OSError:
        return False


def default_nickname() -> str:
    """From the hardware class, never from the hostname."""
    name = platform_name()
    if name == "macos":
        return "mac"
    if name == "linux":
        return "linux-vm" if _is_vm() else "linux"
    return name


def ref(machine: str) -> str:
    return PREFIX + machine


def all_machines(ctx: claims.Ctx) -> dict[str, dict]:
    out = common.git("for-each-ref", "--format=%(refname)", PREFIX, cwd=ctx.cwd).stdout.split()
    return {r[len(PREFIX):]: read_record(r, ctx.cwd) or {} for r in out}


def config_capabilities(ctx: claims.Ctx) -> list[str]:
    caps = ctx.config.get("capabilities", [])
    if isinstance(caps, str):
        caps = [c.strip() for c in caps.split(",") if c.strip()]
    return sorted(set(caps))


def capabilities(ctx: claims.Ctx) -> set[str]:
    """This host's capabilities: its machine record plus the `capabilities` setting."""
    caps = set(config_capabilities(ctx))
    if rev(ref(ctx.me), ctx.cwd):
        caps |= set((read_record(ref(ctx.me), ctx.cwd) or {}).get("capabilities", []))
    return caps


def resolve(name: str, machines: dict[str, dict]) -> tuple[str, str | None]:
    """(resolved ID or the name as typed, warning or None). Raises GrowError when ambiguous."""
    if name in machines:
        return name, None
    for field in ("nickname", "aliases"):
        hits = sorted(m for m, rec in machines.items()
                      if (rec.get(field) == name if field == "nickname" else name in rec.get(field, [])))
        if len(hits) > 1:
            raise GrowError(f"{name!r} is ambiguous: {', '.join(hits)}")
        if hits:
            return hits[0], None
    return name, f"warning: unknown machine {name!r}; recorded as typed"


def _validate(nickname: str | None, caps: list[str], aliases: list[str]) -> None:
    for value in ([nickname] if nickname else []) + aliases:
        if not NICK_RE.match(value):
            raise GrowError(f"invalid nickname or alias {value!r}: use [a-z0-9][a-z0-9-]{{0,31}}")
    for cap in caps:
        if not CAP_RE.match(cap):
            raise GrowError(f"invalid capability {cap!r}")


def _free_nickname(wanted: str, explicit: bool, me: str, machines: dict[str, dict]) -> str:
    taken = {rec.get("nickname") for m, rec in machines.items() if m != me}
    taken |= {a for m, rec in machines.items() if m != me for a in rec.get("aliases", [])}
    if wanted not in taken:
        return wanted
    if explicit:
        raise GrowError(f"nickname {wanted!r} is taken by another machine")
    n = 2
    while f"{wanted[:28]}-{n}" in taken:
        n += 1
    return f"{wanted[:28]}-{n}"


def _marker(ctx: claims.Ctx):
    return ctx.state / "machine.json"


def _write_marker(ctx: claims.Ctx, record: dict) -> None:
    _marker(ctx).write_text(json.dumps({"id": ctx.me, "hostHash": record.get("hostHash"),
                                        "nickname": record.get("nickname")}, sort_keys=True))


def _clone_warning(ctx: claims.Ctx, record: dict, mine: str) -> None:
    if record.get("hostHash") and record["hostHash"] != mine:
        print(f"warning: cloned machine: {ctx.me} is registered with another hostHash "
              f"({record['hostHash']}); this host is {mine}", file=sys.stderr)


def register(ctx: claims.Ctx, nickname: str | None = None, caps: list[str] | None = None,
             aliases: list[str] | None = None) -> dict:
    """Return the machine's record, creating it if absent. First writer wins."""
    caps = sorted(set(caps if caps is not None else config_capabilities(ctx)))
    aliases = sorted(set(aliases or []))
    _validate(nickname, caps, aliases)
    mine = host_hash(ctx.config["repoSalt"])
    marker = _marker(ctx)
    if marker.exists() and nickname is None:
        try:
            data = json.loads(marker.read_text())
            if data.get("id") == ctx.me and data.get("hostHash") == mine and rev(ref(ctx.me), ctx.cwd):
                return read_record(ref(ctx.me), ctx.cwd) or {}
        except (OSError, json.JSONDecodeError):
            pass
    for _attempt in range(TRIES):
        if not claims.fetch(ctx, PREFIX + "*"):
            raise GrowError("cannot fetch refs/machines/*; is the remote reachable?", common.EXIT_HOST)
        machines = all_machines(ctx)
        if ctx.me in machines:
            record = machines[ctx.me]
            _clone_warning(ctx, record, mine)
            _write_marker(ctx, record)
            return record
        nick = _free_nickname(nickname or default_nickname(), nickname is not None, ctx.me, machines)
        record = {"nickname": nick, "aliases": aliases, "platform": platform_name(), "capabilities": caps,
                  "hostHash": mine, "profile": ctx.config.get("profile"), "since": common.utc(claims.now())}
        sha = make_record(record, claims.main_sha(ctx, refresh=True), ctx.cwd)
        if claims.push(ctx, [(ref(ctx.me), sha, "")]):
            _write_marker(ctx, record)
            return record
    claims.fetch(ctx, PREFIX + "*")
    record = read_record(ref(ctx.me), ctx.cwd) if rev(ref(ctx.me), ctx.cwd) else None
    if record:
        _write_marker(ctx, record)
        return record
    raise GrowError(f"could not register {ctx.me} after {TRIES} tries", common.EXIT_HOST)


def heartbeat(ctx: claims.Ctx) -> dict:
    record = register(ctx)
    wanted = {"platform": platform_name(), "profile": ctx.config.get("profile"),
              "capabilities": sorted(set(record.get("capabilities", [])) | set(config_capabilities(ctx)))}
    if all(record.get(k) == v for k, v in wanted.items()):
        return record
    claims.fetch(ctx, ref(ctx.me))
    old = rev(ref(ctx.me), ctx.cwd) or ""
    current = read_record(old, ctx.cwd) if old else {}
    updated = {**(current or record), **wanted}
    sha = make_record(updated, claims.main_sha(ctx, refresh=True), ctx.cwd)
    if not claims.push(ctx, [(ref(ctx.me), sha, old)]):
        raise GrowError("machine record changed while refreshing; run heartbeat again")
    _write_marker(ctx, updated)
    return updated


# --- commands -----------------------------------------------------------------------------

def cmd_register(ctx: claims.Ctx, a) -> int:
    record = register(ctx, a.nickname, a.capabilities, a.alias)
    if a.nickname and record.get("nickname") != a.nickname:
        print(f"warning: already registered as {record.get('nickname')}", file=sys.stderr)
    print(record.get("nickname", ctx.me))
    return EXIT_OK


def cmd_list(ctx: claims.Ctx, a) -> int:
    if not claims.fetch(ctx, PREFIX + "*", timeout=min(3.0, ctx.net)):
        print("warning: fetch failed; showing the last fetched machines", file=sys.stderr)
    mine = host_hash(ctx.config["repoSalt"])
    for machine, rec in sorted(all_machines(ctx).items()):
        flag = ""
        if machine == ctx.me:
            flag = "this" if rec.get("hostHash") == mine else "CLONED"
        print("\t".join([machine, rec.get("nickname", "-"), rec.get("platform", "-"),
                         ",".join(rec.get("capabilities", [])) or "-", rec.get("since", "-"), flag]).rstrip())
    return EXIT_OK


def cmd_heartbeat(ctx: claims.Ctx, a) -> int:
    heartbeat(ctx)
    return EXIT_OK


def cmd_resolve(ctx: claims.Ctx, a) -> int:
    claims.fetch(ctx, PREFIX + "*", timeout=min(3.0, ctx.net))
    machine, warning = resolve(a.name, all_machines(ctx))
    if warning:
        print(warning, file=sys.stderr)
    print(machine)
    return EXIT_OK


def cmd_lanes(ctx: claims.Ctx, a) -> int:
    claims.fetch(ctx, PREFIX + "*", timeout=min(3.0, ctx.net))
    lanes: dict[str, list[str]] = {}
    for machine, rec in all_machines(ctx).items():
        for cap in rec.get("capabilities", []):
            lanes.setdefault(cap, []).append(rec.get("nickname", machine))
    for cap, names in sorted(lanes.items()):
        print(f"{cap}\t{','.join(sorted(names))}")
    return EXIT_OK


def cmd_can(ctx: claims.Ctx, a) -> int:
    if a.capability in ("either", "any"):
        return EXIT_OK
    return EXIT_OK if a.capability in capabilities(ctx) else EXIT_VERDICT


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow machines")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("register")
    r.add_argument("--nickname")
    r.add_argument("--capabilities", nargs="*")
    r.add_argument("--alias", nargs="*", default=[])
    sub.add_parser("list")
    sub.add_parser("heartbeat").add_argument("--hook", action="store_true")
    sub.add_parser("resolve").add_argument("name")
    sub.add_parser("lanes")
    sub.add_parser("can").add_argument("capability")
    return p


COMMANDS = {"register": cmd_register, "list": cmd_list, "heartbeat": cmd_heartbeat,
            "resolve": cmd_resolve, "lanes": cmd_lanes, "can": cmd_can}


def main(argv: list[str], cwd: str | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return COMMANDS[args.command](claims.Ctx(cwd), args)
    except GrowError as exc:
        if args.command == "heartbeat" and args.hook:
            return EXIT_OK
        return common.fail(str(exc), exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
