# Reference kit

A working implementation of the whole [spec](../spec/00-overview.md) in standard-library Python 3.10+, with no dependencies. Copy it into a repository and own it from then on. You don't install it. Every spec scenario is a test.

## Quick start

```sh
python3 kit/grow.py bootstrap /path/to/repo --preset solo-fleet --dry-run   # see the plan
python3 kit/grow.py bootstrap /path/to/repo --preset solo-fleet             # apply it
```

`bootstrap` does the following:

- **Copies the kit** into `scripts/grow/` and `scripts/grow.py`.
- **Writes `AGENTS.md`** with a symlink for each agent vendor, plus `docs/WORKFLOW.md`, which holds the flow and the self-assessment rules.
- **Merges the preset** into `.grow/config.json` and `.grow/budgets.json`.
- **Ignores private files and bytecode.**
- **Installs the hooks.**
- **Records progress** in `.grow/adoption.json`.

It never overwrites an existing file or config key, and running it twice changes nothing. It ends by listing the questions only you can answer: what the repository is, which commands test it, and where the queue lives. After that, everything runs through one command: `python3 scripts/grow.py help`.

## What you get

| You need | Commands | Spec |
|---|---|---|
| Short, correct agent instructions | `check-refs`, `budgets`, `brief`, `ratchets` | [01](../spec/01-instructions.md) |
| No leaks in commits | `hooks`, `guard-paths`, `guard-message` | [02](../spec/02-hygiene.md) |
| A to-do list without a tracker | `items`, `fill` | [03](../spec/03-work-items.md) |
| Agents not to collide | `claims` | [04](../spec/04-claims.md) |
| Checks run once, not per agent | `scope`, `ready` | [05](../spec/05-ready.md) |
| One agent per task, any vendor | `launch`, `tree`, `handoff`, `agents`, `resume`, `stop`, `cleanup` | [06](../spec/06-trees-and-handoff.md) |
| Branches landed together safely | `ship` | [07](../spec/07-bundles-and-ship.md) |
| A merge queue you own | `queue` (server), `submit` (client), `queue-hosted` | [08](../spec/08-queue.md) |
| Machines that tell each other | `machines`, `notices` | [09](../spec/09-machines-and-notices.md) |
| A small machine that doesn't crash | `admit`, `heavy-lock`, `sweep`, `resources` | [10](../spec/10-resources.md) |
| To know when something stopped | `watch`, `health`, `attention`, `history` | [11](../spec/11-monitoring.md) |

## A day with it

```sh
python3 scripts/grow.py brief                                    # what's going on, in a few lines
python3 scripts/grow.py fill --apply                             # start agents on the next ready packages
python3 scripts/grow.py handoff --branch search --friction none  # an agent finishes; nothing is proved yet
python3 scripts/grow.py ship delivery search import              # check the bundle once, queue it, land it, clean up
python3 scripts/grow.py attention                                # anything stopped or waiting on you
```

## Settings worth knowing

- **`GROW_PROFILE`**, per host: `constrained` (the default), `workstation` or `ci-rich`. It sets admission limits and parallelism for that machine.
- **`admission`**: `live` (the default) reads memory, disk, load and pressure before starting agents. `count` checks only `maxAgents`.
- **`fillLaunch`**: `agents` (the default) makes `fill --apply` start agents. `claim` only claims their items.
- **`queueHost`** and **`queueRepo`**: an SSH host and a bare repository path, or `local`. Without them, the queue is not adopted.
- **Agent CLIs:** `grow/models.json` lists example command lines for `claude`, `codex` and `gemini`, in fallback order. The model names and flags are examples. Check them against your installed versions, and put your own list in `.grow/models.json`.

Every setting can be overridden per host with `GROW_<NAME>`. The spec parts list them all.

## Tests

```sh
cd kit && python3 -m unittest discover -s tests -t . -v
```

Copy the tests into a repository with `bootstrap --with-tests`; they run from `scripts/grow_tests/`. A few notice tests need Unix datagram sockets, so they are skipped where those don't exist or a sandbox blocks them.

## Notes

Where the spec leaves a choice open, [`notes/`](notes/) records what the kit does for [trees](notes/trees.md), [ship](notes/ship.md) and the [queue](notes/queue.md). The other modules explain their choices in their docstrings.

## Presets

A preset in [`presets/`](../presets/) holds standing answers, so bootstrap asks only what's new. See [`solo-fleet.json`](../presets/solo-fleet.json). To make your own, copy that file and change the values.
