# 06 · Trees and hand-off

## Problem

- **Shared checkouts:** agents sharing one checkout overwrite each other.
- **Duplicate proving:** agents that each run the full proof waste the scarcest resource, check time, proving work that the shipper will prove again on the combined bundle.
- **Leftover trees:** finished worktrees accumulate until the disk fills.

## Adopt when

Two or more agents at once.

## Contract

### Trees

- **One package, one tree:** one package is done by one agent in one git worktree.
  - Trees live under `<treesRoot>/<name>`, where `name` matches `[a-z0-9][a-z0-9-]*`.
  - The branch is `<name>` unless configured otherwise.
- **Launch:** `launch NAME --package P | --item ID…` does all of this:
  - checks host admission ([10](10-resources.md#admission)) and claims ([04](04-claims.md));
  - creates the tree from a fresh main;
  - claims the items, writes the agent brief (within `briefWords`, see [01](01-instructions.md#context-budgets)) and starts the agent.
- **Tree without an agent:** `tree NAME …` does the same checks and creates the tree, for a session that wants to work in it directly.
- **Agent record:** each launch writes `<common>/grow/agents/<name>.json`:

  ```json
  {"name": "search", "branch": "search", "tree": "<path>", "items": ["search-timeout"], "role": "handoff", "harness": "<tool>", "model": "<model>", "pid": 1234, "startedAt": 1765275300, "launchedBy": "fill"}
  ```

- **Workspace classes:**
  - `code`: a full checkout with dependencies.
  - `docs`: a sparse checkout of documentation and scripts, with no installs. Fast and small, for record-only packages.
- **Unmanaged trees:** worktrees not named by any agent record are reported by the [startup brief](01-instructions.md#startup-brief) and **never removed automatically**.

### Harness adapter

The launcher talks to agent tools through a small adapter per tool:

| Operation | Contract |
|---|---|
| `start(tree, brief, model, effort) → pid` | Starts the tool non-interactively in `tree` with `brief` as the first message |
| `resume(name, message)` | Continues the same agent with a new message, or starts a fresh session with the brief, the progress note and `message` |
| `alive(pid) → bool` | Reports whether the agent is still running |
| `limitReached(log) → bool` | Detects a usage-limit stop from the tool's output |

- **Fallback:** on `limitReached`, the launcher may restart the package with the next model or tool in `.grow/models.json`, from the pushed branch and the progress note.
- **Vendor-specific code:** adapters are the only vendor-specific code in the system.

### Roles

| Role | The agent does | Then |
|---|---|---|
| `handoff` (default) | Works the package. Runs focused checks: the full unit suite of each touched unit, plus checks named in the brief. Commits and pushes | Runs `handoff` and stops |
| `self-submit` | Same, then runs [ready](05-ready.md) | [Ships](07-bundles-and-ship.md) its branch alone and owns it to landing |

- **When self-submit is allowed:** only for a branch that must ship alone, or an urgent fix others wait on. The launch records why.
- **Brief check:** the launcher refuses a hand-off brief that tells the agent to run the full ready.

### Hand-off record

`handoff [--branch B]` publishes `refs/handoffs/<tip>`: an empty-tree commit whose parent is the tip, with the message:

```json
{"kind": "handoff", "branch": "search", "head": "<tip sha>", "by": "m-1a2b3c4d5e6f", "session": "s-42", "at": 1765275300, "friction": "none"}
```

- **Before publishing,** it fetches main and runs ready's fast **source** checks (formatting, static rules, the guards) on the tip merged with main. It refuses on any finding. A finding at this point costs minutes; found later, in a ship, it costs an hour.
- **One tip per branch:** one tip is handed off per branch. A new hand-off replaces the old one.
- **Withdrawn when:** the agent is resumed, given more items, falls back to another model, or is folded into another agent.
- **Admitted anywhere:** a ship on any machine accepts a published hand-off.
- **Friction is required:** the `friction` field is required. It carries the [self-assessment](01-instructions.md#self-assessment-rules) line.

### Claim states

| State | When |
|---|---|
| `ready` | The pushed tip has a valid proof |
| `handed off` | The pushed tip has a hand-off |
| `working` | Anything else |

### Cleanup

- **After landing,** the shipper:
  1. retires landed agents' records;
  2. removes their trees, only after their processes have stopped;
  3. releases its claims on each landed input, and deletes that input's hand-off record;
  4. deletes merged branches, locally and on the remote if owned, only while they still point at the landed tip;
  5. prunes receipts.

  An input counts as landed when main contains its tip, or when `refs/queue/landed/<tip>` names a candidate that main contains (a squash landing).

  A cleanup step that fails ends the ship with exit `4`, naming the step.
- **Helper trees:** trees made by helper sessions (subagents) are removed as soon as their commits are on the package branch.
- **Tree budget:** when free disk falls below `diskReserve + treeComfortGiB`, the host sweep ([10](10-resources.md#disk)) removes finished trees, oldest hand-off first. A tree is finished when it is:
  - exited (no process inside);
  - clean;
  - pushed;
  - handed off or landed.

  Removal has two phases: rename into `<treesRoot>/.reclaiming/`, then delete. Branch, claim and agent record are kept.
- **Unknown state:** a tree whose state cannot be determined is kept.

## Settings

| Setting | Default |
|---|---|
| `treesRoot` | `<repo parent>/<repo>-trees` |
| `maxAgents` | 3, as a ceiling; [admission](10-resources.md) decides |
| `treeComfortGiB` | 4 |

## Scenarios

```
S-06-1  Hand-off checks first
Given  a tip with a formatting error
When   handoff runs
Then   it exits 1 and no refs/handoffs ref is created

S-06-2  Hand-off replaced
Given  branch B handed off at tip X, then the agent commits Y and hands off
When   refs are listed
Then   B's claim state is handed off at Y and the hand-off at X no longer admits B

S-06-3  Resume withdraws hand-off
Given  B is handed off at X
When   resume B "fix the review finding" runs
Then   B's state is working

S-06-4  Brief refuses full proof
Given  a hand-off brief that contains the ready command
When   launch runs
Then   it exits 1 naming the line

S-06-5  Unmanaged tree kept
Given  a worktree created by hand, named by no agent record
When   the host sweep runs below reserve
Then   it is reported and not removed

S-06-6  Finished tree removed
Given  free disk below reserve + comfort, and tree T exited, clean, pushed and landed
When   the host sweep runs
Then   T is renamed into .reclaiming and deleted; branch and claim records remain

S-06-7  Usage-limit fallback
Given  an agent whose log shows its tool's usage-limit message
When   the launcher's watch sees it
Then   the package restarts on the next entry in models.json from the pushed branch with the progress note
```

## Reference

The kit implements this part in [`trees.py`](../kit/grow/trees.py), [`harness.py`](../kit/grow/harness.py). Its scenarios are the tests in [`test_trees.py`](../kit/tests/test_trees.py), [`test_harness.py`](../kit/tests/test_harness.py).
