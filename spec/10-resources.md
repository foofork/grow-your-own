# 10 · Resources

## Problem

Parallel agents, builds, simulators and test suites can exhaust memory and disk. On a laptop this means swapping, kernel panics or a full disk that stops every ship. Fixed limits ("3 agents") are wrong in both directions:

- **Too high:** they admit work when other software is using the memory.
- **Too low:** they block work when the machine is idle.

## Adopt when

Any machine runs more than one agent, or heavy checks (simulators, browser suites, large builds).

## Contract

### Admission

`admit [--for agent|heavy|check]` measures the machine **now** and answers `ok`, `wait <reason>` or `refuse <reason>`.

| Floor | Default | Kind |
|---|---|---|
| Free memory | `memReservePct` of RAM | Momentary |
| Free disk | `diskReservePct` of the volume | Persistent |
| Load per CPU | `maxLoadPerCpu` | Momentary |
| Memory pressure (OS signal, 0–100) | `maxPressure` | Momentary, unless critical |
| Swap growth | `maxSwapGiB` | Persistent |

- **Momentary problems** wait up to `settleSeconds` for the machine to settle, then answer `wait`.
- **Persistent problems** answer `refuse` at once.
- **Admission is for new starts only:** no job control. Running jobs are never paused or killed.
- **Agent count:** agents are counted from live processes in this repository's trees, not from records or labels. Other projects' processes count only through the memory and load they use.
- **Ceiling:** `maxAgents` is a ceiling, not a target. Admission decides below it.
- **Launch order:** launches are serialised through a FIFO, and `launch --wait` waits instead of failing.
- **Unknown means alive:** a process whose state cannot be read counts as alive.

### Start caps

When a check starts, admission also prints caps derived from headroom (free memory above the reserve):

| Cap | Rule |
|---|---|
| Test workers | `floor(headroom / workerGiB)`, at least 1 |
| Parallel heavy subprocesses | ≤ 2 |
| Container memory | headroom / 2, clamped to 512 MiB – 4 GiB |
| Parallel lanes | 4 when headroom ≥ 16 GiB and ≥ 16 CPUs; 2 when ≥ 8 GiB and ≥ 8 CPUs; else 1 |

**Load throttle:** above 1.5 load per CPU, a multi-step run starts one step at a time. It resumes parallel starts below 1.25. The first step always starts.

### Heavy lock

`heavy-lock [--class C] [--log PATH] -- CMD…` runs `CMD` when a heavy slot is free.

- **Queue:**
  - FIFO ticket files per class in `<tmp>/grow-heavy/<class>/`, checked every 0.5 s.
  - A ticket whose owner died, or that has not been refreshed for 120 s, is stale and removed.
- **Priority:**
  - Ship checks go ahead of agent checks.
  - An agent waiting longer than `heavyAgeSeconds` can no longer be passed.
- **Nesting:** nested calls see `GROW_HEAVY_HELD=1` and run at once.
- **Self-deadlock refusal:** a waiter is refused when its own idle processes (simulators, dev servers, watchers, each over 512 MiB) cause the pressure it waits on. The refusal names those processes.
- **Log:** `--log PATH` writes `PATH.exit.json` as `{exit, signal, logSha256}`.
- **Slots:** 1 by default. A second slot is **earned from evidence**, and only when all of these hold:
  - RAM ≥ 22 GiB;
  - at least 3 recent solo heavy runs, each over 5 s, with no unsafe memory sample since;
  - the budget fits. The budget is `max(4 GiB, peak × 1.25 + 512 MiB)`, and total and free memory must each be ≥ 2 × budget + reserve + 2 GiB;
  - swap ≤ 1 GiB and pressure low.
- **Evidence journal:** host-local, bound to the boot and to the exact RAM size, keeping 7 days and at most 20 samples. Missing or corrupt evidence means 1 slot.

### Disk

`sweep` runs from a timer (default every 10 min) and frees only what this system created.

- **Temp files** of this system: removed after 2 h without a live lock, or after 15 min quiet when disk is below reserve.
- **Build caches** under this repository's own cache roots: entries older than `cacheDays` are removed, and the total is capped at `cacheCapGiB`.
- **Finished trees:** see [06](06-trees-and-handoff.md#cleanup).
- **Never touched:** shared toolchain caches (language package caches, OS developer caches), another project's files, or any directory containing a `.git`.
- **Size:** each sweep is bounded to 15 s of deletion and logs to a rotating file (1 MiB × 3).

A disk-low stop on a shared server is treated as **runaway growth to investigate**, not routine pruning.

### Exclusive turns

Work that measures performance (benchmarks, timing budgets) takes an **exclusive turn**: it holds the CI runner and measurement locks. It waits up to `exclusiveWaitMinutes`, then exits `75`. Measured stages never share the machine with other heavy work.

## Settings and profiles

| Setting | Constrained laptop | Workstation | CI-rich |
|---|---|---|---|
| `memReservePct` | 20 | 15 | 10 |
| `diskReservePct` | 5 | 5 | 5 |
| `maxLoadPerCpu` | 0.75 | 1.0 | 1.5 |
| `maxPressure` | 25 | 40 | 60 |
| `maxSwapGiB` | 4 | 8 | 8 |
| `settleSeconds` | 30 | 30 | 15 |
| `maxAgents` | 3 | 6 | 12 |
| `workerGiB` | 8 | 4 | 2 |
| `heavyAgeSeconds` | 1200 | 1200 | 600 |
| `treeComfortGiB` | 4 | 16 | 64 |
| `cacheDays` / `cacheCapGiB` | 14 / 4 | 14 / 20 | 30 / 100 |
| `exclusiveWaitMinutes` | 60 | 60 | 30 |

The [assessment](../ADOPT.md#step-0--assess) chooses a profile from measured RAM, disk and cores. Admission still measures live state at every start, so a profile only sets the floors.

## Scenarios

```
S-10-1  Live state, not counts
Given  maxAgents 3, one agent running, and free memory below the reserve because of another program
When   admit --for agent runs
Then   it answers wait (memory) after settleSeconds

S-10-2  Disk refuses at once
Given  free disk below diskReservePct
When   admit --for heavy runs
Then   it answers refuse (disk) without waiting

S-10-3  Ship before agent, but no starvation
Given  an agent ticket waiting 1300 s and a ship ticket arriving now
When   a heavy slot frees
Then   the agent runs first

S-10-4  Self-deadlock refused
Given  a waiter whose own idle simulator uses 3 GiB and memory is below the reserve
When   heavy-lock waits
Then   it refuses, naming the simulator process

S-10-5  Second slot needs evidence
Given  a 32 GiB machine with only 2 recorded solo runs
When   slots are computed
Then   slots = 1

S-10-6  Foreign caches untouched
Given  disk below reserve and a 30 GiB language package cache outside the repository's cache roots
When   sweep runs
Then   that cache is unchanged

S-10-7  Unknown liveness keeps the tree
Given  a finished tree whose process table cannot be read
When   sweep runs
Then   the tree is kept
```

## Reference

The kit implements this part in [`resources.py`](../kit/grow/resources.py). Its scenarios are the tests in [`test_resources.py`](../kit/tests/test_resources.py).
