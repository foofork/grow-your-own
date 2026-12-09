#!/usr/bin/env python3
"""grow: the reference kit's single entry point. Standard library only.

    python3 grow.py <command> [args...]
    python3 grow.py help
"""
from __future__ import annotations

import importlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

# command -> (module, function, one-line help)
COMMANDS = {
    "bootstrap":     ("bootstrap", "main", "set up a repository from a preset"),
    "check-refs":    ("refs", "main", "check instruction links, commands, flags and symlinks"),
    "budgets":       ("budgets", "main", "check instruction word budgets"),
    "guard-paths":   ("guards", "main_paths", "scan for home paths, private addresses, denylisted terms"),
    "guard-message": ("guards", "main_message", "scan a commit message"),
    "hooks":         ("hooks", "main", "install | status | uninstall git hooks"),
    "claims":        ("claims", "main", "claim | release | list | heartbeat | nudge | answer | takeover | transfer | adopt | whoami"),
    "scope":         ("scope", "main", "classify a change: docs-only | packages | global | full"),
    "ready":         ("ready", "main", "prove a branch or ordered bundle once"),
    "launch":         ("trees", "main_launch", "launch a claimed package in its own tree"),
    "tree":           ("trees", "main_tree", "create a claimed tree without an agent"),
    "handoff":        ("trees", "main_handoff", "check and publish a hand-off (no proving)"),
    "agents":         ("trees", "main_agents", "list | add items | watch agents"),
    "resume":         ("trees", "main_resume", "withdraw a hand-off and resume the agent"),
    "stop":           ("trees", "main_stop", "stop the recorded agent"),
    "cleanup":        ("trees", "main_cleanup", "clean landed or finished trees (--sweep for the tree budget)"),
    "ship":           ("ship", "main", "prove an ordered bundle once, submit it, follow it to landing"),
    "queue":          ("queue", "main", "server: submit | status | cancel | retire | takeover | run-once"),
    "submit":         ("queue_client", "main", "upload inputs and submit to the self-hosted queue"),
    "queue-hosted":   ("queue_hosted", "main", "open one bundle PR and add it to a hosted merge queue"),
    "items":         ("items", "main", "add | add-batch | search | list | show | note | close | reopen | packages | ready | check"),
    "fill":          ("fill", "main", "fill free agent slots from the next-up list (--apply | --disable R | --enable)"),
    "machines":      ("machines", "main", "register | list | heartbeat | resolve | lanes | can: machine records"),
    "notices":       ("notices", "main", "stream | wake | pushed | receiver | inbox | ack | orchestrator | broadcast | wait"),
    "admit":          ("resources", "main_admit", "ok | wait <reason> | refuse <reason> from live machine state"),
    "heavy-lock":     ("resources", "main_heavy", "run a command when a heavy slot is free"),
    "sweep":          ("resources", "main_sweep", "free only what grow created (temp, own caches, finished trees)"),
    "resources":      ("resources", "main", "admit | heavy-lock | sweep | settings | slots"),
    "watch":          ("monitor", "main_watch", "action events for unattended agents (--until-action, --once)"),
    "health":         ("monitor", "main_health", "queue and host health events"),
    "attention":      ("monitor", "main_attention", "stopped requests, nudges, quiet claims, health (--count)"),
    "history":        ("monitor", "main_history", "failure history from CI metrics (--days N)"),
    "queue-snapshot": ("monitor", "main_snapshot", "queue host side: JSON facts for watch/attention"),
    "brief":         ("brief", "main", "startup brief within sessionWords; --full for everything"),
    "ratchets":      ("ratchets", "main", "check | count: count-only violation baselines"),
}


def usage() -> str:
    width = max(map(len, COMMANDS))
    lines = ["usage: grow.py <command> [args...]", ""]
    lines += [f"  {name.ljust(width)}  {help_}" for name, (_, _, help_) in COMMANDS.items()]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("help", "-h", "--help"):
        print(usage())
        return 0
    name, rest = argv[0], argv[1:]
    if name not in COMMANDS:
        print(f"unknown command {name!r}\n\n{usage()}", file=sys.stderr)
        return 1
    module_name, func, _ = COMMANDS[name]
    try:
        module = importlib.import_module(f"grow.{module_name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"grow.{module_name}":
            print(f"{name}: not in this copy of the kit", file=sys.stderr)
            return 1
        raise
    from grow.common import GrowError
    try:
        return int(getattr(module, func)(rest) or 0)
    except GrowError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 75


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
