# 05 · Ready

## Problem

Agents make code cheap. Verifying it is not, and verification becomes the bottleneck:

- every agent proves its own branch;
- the same checks run again on the same tree;
- one failure is reported per run, so it takes many runs to find them all;
- branches that each pass can still break when combined.

## Adopt when

The full check suite takes more than a few minutes, or more than one agent lands per day.

## Contract

### Scope

`scope BASE HEAD [--json] [--paths P…]` classifies a change. The change is `git diff BASE...HEAD`, counted from the merge base. With `--paths`, it classifies the given paths instead, reading their modes at `HEAD` (a path absent at `HEAD` counts as a regular file). It prints:

```json
{"scope": "packages:search,api", "reason": "changed src/search", "paths": ["src/search/x.ts"], "base": "<sha>", "head": "<sha>"}
```

**`scope` values:**

| Value | Meaning |
|---|---|
| `docs-only` | Every changed path is docs-eligible (below) |
| `packages:<a,b>` | Changes map to named units |
| `global` | A path matches `global` |
| `full` | Anything else |

**Rules file.** `.grow/scope.json`, read **at BASE** (the trusted side), so a change cannot loosen its own classification:

```json
{
  "units":        {"search": ["src/search/**"], "api": ["src/api/**"]},
  "global":       ["package.json", "tools/**"],
  "docs":         ["research/**", "prototypes/**"],
  "instructions": ["docs/WORKFLOW.md"]
}
```

- **Globs:** `**` crosses folders; `*` and `?` stay inside one path segment; a trailing `/` means everything below. `.grow/**` is always global.
- **Docs-eligible:** a path whose git mode is regular (`100644`) and that is Markdown (`.md`), a documentation image, or matched by `docs`.
- **Documentation image:** a `.png`, `.jpg`, `.jpeg`, `.gif`, `.svg` or `.webp` file inside a folder named `docs`.
- **Never docs-eligible:**
  - instruction files: `AGENTS.md`, every file `AGENTS.md` links to (read at HEAD), and `instructions` globs;
  - configuration: any path with a segment starting with `.` (so all of `.grow/`), and anything matched by `global`;
  - executables, symbolic links and submodules (any mode other than regular).
- **A rename** counts both paths.

**Classification,** in order:

1. An empty diff, missing or invalid rules, or a git failure → `full`.
2. Every path docs-eligible → `docs-only`.
3. A path that is not docs-eligible and matches no unit or `global` → `full`.
4. Any `global` path → `global`.
5. Otherwise `packages:` the matched units. A docs path that matches a unit includes that unit; a docs path that matches none adds nothing and does not force `full`.

**Trusted copy:** CI runs an installed copy of the scope rules, kept outside the checkout under test.

### Checks

`.grow/checks.json`, read from the merged tree, lists checks:

```json
[
  {"id": "format",  "cmd": ["npm", "run", "format:check"], "tier": "fast", "units": ["*"]},
  {"id": "unit",    "cmd": ["npm", "test", "--", "{unit}"], "tier": "fast", "units": ["*"], "per": "unit"},
  {"id": "e2e",     "cmd": ["npm", "run", "e2e"], "tier": "server", "units": ["web"], "needs": ["unit"]}
]
```

| Field | Meaning |
|---|---|
| `cmd` | An argument list, never a shell string. `{unit}` is replaced per unit when `per` is `unit` |
| `tier` | `fast` (service-free, local) or `server` (needs services, runs in CI) |
| `units` | The units the check applies to; `*` means all |
| `needs` | Checks that must pass first. A failure stops only its dependants. A needed check joins the plan, transitively. Needing a per-unit check means needing all its instances. An unknown ID exits 1 |
| `always` | Runs for every `packages:` scope |
| `optional` | Runs only within the optional budget (below) |
| `docs` | Runs for `docs-only` |

**Plan for a change:**

- `docs-only`: the checks marked `docs` only.
- `packages:…`: checks whose units intersect or include `*`, plus every check marked `"always": true`.
- `global` or `full`: every check.

**Per-unit expansion:** a `per: unit` check's pool is its `units` (for `*`, every unit named in `scope.json` at the base or merged tree, or in any check). It runs once for each pool unit in the `packages:` scope. When no pool unit is in scope (as for `global`, `full`, or an `always` check outside the changed units), it runs for the whole pool. Instances are named `<id>:<unit>`.

### Ready

`ready [--base REF] [--bundle B1 B2 …] [--list]` proves a branch or an ordered bundle.

**Inputs:** without `--bundle`, the input is this checkout's `HEAD`. With `--bundle`, each name resolves to the pushed branch on the remote first, then a local ref; an unknown name exits 1.

Steps, in order:

1. **Conflict scan.** Trial-merge the inputs, in order, onto a fresh fetch of the base.
   - It reports every conflict, not only the first, and says whether each is **with the base** or **with earlier inputs**. Both fail.
   - **Trial-merge commit:** each merge uses a fixed identity, a message naming the input branch and, as its dates, the newest commit time among the base and the inputs. The same base and named inputs always give the same commit. An input that already contains the base fast-forwards.
   - **In-flight branches:** the branches named by claims under `refs/claims/<id>`, excluding the inputs and branches already in the base. Conflicts with them are only reported. Queue requests are not yet included.
2. **Plan.** Compute the plan for the merged tree. `--list` prints it and stops.
3. **Fast tier.** Run every planned `fast` check on the merged tree:
   - independent checks run in parallel, up to `readyWorkers` at once;
   - **shortest first:** checks with a known duration (the latest recorded in any step receipt) go first, shortest first; the rest follow in config order;
   - **report all failures:** every independent check runs to the end, and a failure stops only checks that `need` it.
4. **Server tier.**
   - **With `presubmitCommand`** (an argument list, `{tree}` and `{head}` replaced; with neither placeholder, the tree SHA is appended): send the `server` checks as one presubmit and wait. It is not sent when the fast tier had any failure; those checks are reported as not run.
   - **Without it:** run them locally, reporting all failures like the fast tier.

**Repeat avoidance:**

- **Nothing runs twice:** a check that passed on the same tree under the same inputs (see [Receipts](#receipts)) is not run again.
- **Optional checks budget:** the budget is `readyBudgetMinutes` counted from the start of ready. An `optional` check starts only if its known duration (zero if unknown) still fits. Those not run are recorded as `left` for CI.

**Exit codes:**

- `0`: all passed.
- `1`: a check or conflict failed. Every failure is listed with its first error line. A verdict failure beats host problems.
- `2`: only host problems (no verdict), or the proof could not be published (the local receipt is kept).
- `4`: passed, but the temporary trial-merge worktree could not be removed.

**Check exit codes:** a check that exits `2`, or a command that cannot start, is a host problem; any other non-zero exit is a verdict. A tool that exits `2` for a verdict must be wrapped so it maps that to another code.

**Who runs it:** ready runs **once per bundle, by the shipper** ([07](07-bundles-and-ship.md)). Package agents run focused checks and hand off ([06](06-trees-and-handoff.md)).

### Receipts

**Proof receipt** for a passed ready:

```json
{
  "schema": 1,
  "head": "<tip sha>",
  "base": "<base sha>",
  "tree": "<tree sha>",
  "commands": ["format", "unit:search", "e2e"],
  "runner": "<sha256 of the ready implementation files>",
  "toolchain": {"node": "22.11.0"},
  "platform": "Linux-6.8-x86_64",
  "passed": true,
  "left": [],
  "seconds": 412,
  "machine": "m-1a2b3c4d5e6f",
  "at": 1765275300,
  "inputs": ["<input tip sha>"]
}
```

- **`head`** is the trial-merge result: the input tip itself when it already contains the base, otherwise the deterministic trial-merge commit.
- **`inputs`** lists the input tips, in order.
- **`at`** lets `receiptMaxAgeHours` be enforced.
- **`runner`** is the sha256 over the names and bytes of the files that decide a verdict: the ready runner, the scope rules and their shared helpers. Other tooling does not count, so changing it does not invalidate proofs.
- **`toolchain`** pins: `.grow/config.json` at the commit maps names to argument lists (`"toolchain": {"node": ["node", "--version"]}`). Each pin is the first non-empty output line. A pin command that fails is a host problem.

**Storage:**

- Local copy: `<common>/grow/proofs/<head>.json`.
- Published copy: `refs/proofs/<head>`, an empty-tree commit whose **parent is the tip** and whose message is the receipt. A rerun replaces the ref. The push is leased: create when absent, otherwise update on the SHA read.

**A receipt is valid when all of these hold:**

- `head` matches the tip;
- `passed` is true and `commands` is not empty;
- `runner` recomputes to the same digest;
- `toolchain` equals the pins at the tip (platform is recorded but not compared);
- `base` is an ancestor of the tip.

**Other rules:**

- **Empty plan:** an empty plan writes no receipt. Neither does a run where every planned check was optional and left; both exit 0.
- **Carry-forward:** when a tip only merges main into a proved tip, it keeps that tip's receipt (`carriedFrom`). Conditions:
  - one parent is on main (either parent order is tried);
  - its tree equals git's automatic merge;
  - merging current main into both tips gives the same tree.

  The proved tip may itself carry forward, up to a depth of 20.
- **Step receipts** (`<common>/grow/steps/<tree>.json`) record each check that actually ran, so a rerun of the same tree skips it. A recorded pass counts only when its argument list, runner digest and toolchain all match. Skipped, partial or host-problem steps get no credit.
- **Pruning:** receipts are pruned once their tip has landed or no branch holds it.

### Cache custody

- **Who writes the shared cache:** if checks use a shared build cache, only a **passed exact-candidate CI run** may promote entries into it. Every other run reads it, or uses a disposable copy.
- **Local cache:** a local cache may skip a local step, but **never** admits a request to the queue. CI's run on the exact candidate is the final judge.

## Settings

| Setting | Default |
|---|---|
| `readyWorkers` | 6, lowered by [admission](10-resources.md#admission) |
| `readyBudgetMinutes` | 15 |
| `receiptMaxAgeHours` | 24, for reuse by CI at landing |

## Scenarios

```
S-05-1  Unknown path fails closed
Given  a change to a path no scope rule maps
When   scope runs
Then   scope is full

S-05-2  Instructions are not docs-only
Given  a change only to AGENTS.md
When   scope runs
Then   scope is not docs-only

S-05-3  Report all failures
Given  checks A and B are independent and both fail, and C needs A
When   ready runs
Then   A and B both report failure, C is not run, and exit is 1 listing A and B

S-05-4  Host problem is not a verdict
Given  the machine runs out of disk during a check
When   ready runs
Then   it exits 2 and writes no receipt

S-05-5  Nothing runs twice
Given  a step receipt shows "unit:search" passed on tree T
When   ready runs again on tree T
Then   unit:search is not executed

S-05-6  Receipt bound to runner
Given  a proof receipt for tip X, then the ready implementation file changes
When   the receipt is validated
Then   it is invalid

S-05-7  Carry-forward on clean main merge
Given  tip X has a valid receipt, and tip Y = merge of main into X with no conflicts
When   Y is validated
Then   Y carries X's receipt with carriedFrom = X

S-05-8  Bundle conflict
Given  bundle [A, B] where B conflicts with A
When   ready --bundle A B runs
Then   it exits 1 in the conflict scan naming B and the files

S-05-9  Scope rules come from the base
Given  a branch that edits .grow/scope.json to map its unmapped path to a unit
When   scope runs against the branch
Then   the rules at BASE apply: the path is still unmapped and scope is full

S-05-10 Same inputs, same proof head
Given  bundle [A, B] where neither contains the base
When   ready --bundle A B runs twice on the same base
Then   both receipts have the same head, and inputs is [A's tip, B's tip]

S-05-11 A verdict beats a host problem
Given  check A fails with exit 1 and independent check B exits 2
When   ready runs
Then   it exits 1 and lists A as failed and B as a host problem
```

## Reference

The kit implements this part in [`scope.py`](../kit/grow/scope.py), [`ready.py`](../kit/grow/ready.py). Its scenarios are the tests in [`test_ready.py`](../kit/tests/test_ready.py).
