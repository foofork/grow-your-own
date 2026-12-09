# grow-your-own

*Your own agent delivery system, grown from git and scripts.*

**Run a fleet of coding agents across one or many machines, even small ones, using nothing but git, SSH and scripts you own.**
No collisions, no repeated CI, no broken main. Works with Claude Code, Codex, Gemini, Cursor or any agent. No service, nothing to install.

```mermaid
flowchart LR
    A[Work item] --> B[Claim]
    B --> C[Own worktree<br/>one agent]
    C --> D[Hand-off]
    D --> E[Bundle of ~3<br/>checked once]
    E --> F[Queue lands the<br/>exact tested commit]
    F --> G[(main)]
    C -. "repeated a fix twice?" .-> H[Make it a check]
    H -. next time it's automatic .-> C
```

**The big wins:**

- **More agents, same hardware.** Run as many agents as your machines can actually handle, from one laptop to several boxes, without crashes or collisions. Agents start only when live memory, disk and load allow.
- **Less waiting.** Work is checked once and lands in batches, so CI stops being the bottleneck and main stays green.
- **Less babysitting.** Agents coordinate through git and hand work over. Machines push notices to each other, and to you, when something needs attention. Nothing polls.
- **It gets better as you use it.** Repeated mistakes become checks, so the system improves with your project instead of drifting.
- **Yours entirely.** There is no vendor, service or framework to outgrow. Every piece is a script you can read and change.

**No need for** an issue tracker, a merge-queue service, an orchestrator app, notification bots or a CI dashboard.

**Start:**

- **New repository:** `python3 kit/grow.py bootstrap /path/to/repo --preset solo-fleet`
- **Existing repository:** tell your agent *"Follow ADOPT.md for this repository."*

> **If you are an agent:** read [`ADOPT.md`](ADOPT.md) and follow it. Assess the repository first. Propose each step, then apply it in this repository's own language. Merge with existing files; never overwrite them. Test each step against its scenarios in [`spec/`](spec/00-overview.md). Record progress in `.grow/adoption.json`. [`kit/`](kit/) is a working Python reference you may copy or translate.

## What you get

| You need | It gives you | Commands |
|---|---|---|
| Agents not to collide | Claims as git refs, liveness, safe takeover | `claims` |
| A to-do list without a tracker | Markdown work items; free agent slots filled automatically | `items`, `fill` |
| One agent per task, any vendor | Isolated worktrees, launch with fallback between vendors, hand-off | `launch`, `handoff`, `agents`, `cleanup` |
| Checks run once, not per agent | Scoped checks, every failure in one pass, receipts so nothing reruns | `scope`, `ready` |
| Branches landed together safely | Ordered bundles; a failing input is dropped and the rest land | `ship` |
| A merge queue you own | A queue on any SSH machine, or an adapter for a hosted one | `queue`, `submit`, `queue-hosted` |
| Machines that tell each other | Push notices per machine; nothing polls | `machines`, `notices` |
| A small machine that doesn't crash | Admission from live memory, disk and load; a heavy-work lock; cleanup of only what it created | `admit`, `heavy-lock`, `sweep` |
| To know when something stopped | Watchers, attention list, failure history | `watch`, `attention`, `history` |
| Short, correct agent instructions | One `AGENTS.md` with vendor symlinks, word budgets, link checks, a bounded startup brief | `check-refs`, `budgets`, `brief` |
| No leaks in commits | Home-path, private-address, denylist and attribution guards in your hooks | `hooks`, `guard-paths` |

**Take only what you need.** One agent: instructions and hygiene. A few agents on one machine: add items, claims, ready, trees and ship. Several machines: add the queue, notices, resources and monitoring.

## Why it exists

Agents made writing code cheap. They didn't make checking it cheap. With a few agents in parallel, CI time and quality become the bottleneck. Agents also pick up the same work, prove the same checks over and over, break main in combination, stall unseen, and fill the disk.

The usual answer is a stack of products: an issue tracker, a merge queue service, an orchestrator app, notification bots, CI orchestration and dashboards. This takes the other path: **a loop that grows your own tooling.**

1. **Surface repetition.** Agents report what they repeated instead of quietly absorbing it.
2. **Make it deterministic.** A correction given twice becomes a check or a script.
3. **Budget the tooling.** Build tooling only when it blocks delivery.
4. **Prune.** Remove checks that stop paying for themselves.

This repository is what that loop produced for one person running a fleet of agents. Use it as a head start. The [essay](ESSAY.md) tells the longer story.

**Not for you if** you run one agent at a time and your CI is fast. A hosted merge queue and an issue tracker are enough.

## What's in the repository

| | |
|---|---|
| [`ADOPT.md`](ADOPT.md) | The procedure an agent follows to adopt it, step by step |
| [`spec/`](spec/00-overview.md) | The contract per part: formats, refs, commands, failures, and test scenarios. It is language-neutral |
| [`kit/`](kit/) | A working reference in standard-library Python, with one test per scenario |
| [`presets/`](presets/) | Standing answers, so setup asks only what's new |
| [`policies/`](policies/README.md) | 30 opinion cards, each with the incident behind it and when to choose differently |
| [`ESSAY.md`](ESSAY.md) | Why it exists and what it changed |

**Status:** a living spec, version 0.2 (December 2026), still improving. See the [`CHANGELOG.md`](CHANGELOG.md). Licence: [MIT](LICENSE).
