# 08 · Queue

## Problem

Branches that each passed their checks can still break main once combined. Main moves while a branch waits, and two branches can each be fine alone but clash together. The only safe landing is to test the exact commit that main will become, and then move main to that commit, nothing else.

## Adopt when

Several landings a day, or main has broken after a "green" merge. There are two ways to adopt this part:

- **A. Hosted merge queue.** Use the git host's merge queue (or a service). `ship` opens **one pull request per bundle**: a branch named `bundle/<NAME>` containing the inputs merged in order, with the input list in the description. It then adds the pull request to the hosted queue. Sections [Request](#request) to [Policy upkeep](#policy-upkeep) below describe what to expect from the hosted queue. Drop-the-culprit happens in `ship`, by resubmitting the survivors.
- **B. Self-hosted queue.** A bare repository on any machine reachable by SSH, plus a worker run by a timer. This needs no third-party service. The rest of this part specifies it.

## Contract (self-hosted)

### Layout

- **Remote:** a bare repository is the shared remote for every machine.
- **Worker:** runs `queue run-once` on a timer: at boot, then a few seconds after each run ends (default 15 s). Each run takes a non-blocking lock on `worker.lock`. A held lock returns `{"state": "busy"}`.
- **State files:** request records live in `<queue state>/requests/<name>.json`. CI status lives in `<ci state>/<candidate sha>/status`.
- **Trust model:** CI runs under the same account as the queue. This suits trusted contributors and agents, not a public sandbox.

### Commands

| Command | Behaviour |
|---|---|
| `queue submit NAME SHA…` | Records a request. Called over SSH by `ship` |
| `queue status [NAME] [--active]` | Shows state |
| `queue cancel NAME` | Cancels a request ([Cancel](#cancel)) |
| `queue retire NAME --reason R` | Retires a stopped request |
| `queue takeover NAME` | Takes over a stopped request ([Takeover](#takeover)) |
| `queue run-once` | The worker's step |

### Refs

| Ref | Holds |
|---|---|
| `refs/queue/inputs/<name>/<n>` | The client's uploaded input `n` |
| `refs/queue/requests/<name>/<n>` | The immutable pin of input `n`, made at submit |
| `refs/queue/candidates/<name>` | The candidate under test |
| `refs/queue/landed/<input sha>` | A marker that this input landed |
| `refs/archive/<name>/<n>` | The pins, moved here after landing. Pruned after 30 days |

### Request

```json
{
  "schema": 1,
  "name": "search-1209a",
  "inputs": ["<sha>", "<sha>"],
  "branches": ["search", "import"],
  "order": 1765275300123456789,
  "owner": "m-1a2b3c4d5e6f",
  "overrides": [],
  "state": "testing",
  "base": "<sha>",
  "candidate": "<sha>",
  "tree": "<sha>",
  "ciExitCode": null,
  "reason": null,
  "stateTimes": {"submitted": 1765275300, "testing": 1765275400},
  "attempts": []
}
```

**Field rules:**

- `name` matches `[a-z0-9][a-z0-9-]{0,63}`.
- `order` is a monotonic nanosecond timestamp and sets queue position.
- `owner` is the submitting machine.

**Validation at submit:**

- Inputs are distinct full SHAs.
- Each input descends from the repository's history root.
- Inputs contain no conflict markers.
- The uploaded refs equal the listed SHAs.
- The [guards](#guards) pass.

### States

```
submitted → preparing → prepared → testing → promoting → landed
                 ↘ blocked ↗
terminal: landed | failed | conflict | superseded | retired
```

| State | When |
|---|---|
| `blocked` | Main has no passed CI result yet, or the request waits on a request ahead |
| `conflict` | Merging the inputs onto main conflicts. Set only when the base is main itself |
| `failed` | CI on the candidate did not pass |
| `superseded` | Its tree is already on main (no-op); the queue's policy changed under it; it was cancelled; or its evidence no longer binds |
| `retired` | A stopped request closed by hand |

### Candidates

**Building a candidate:**

1. Start from the candidate of the request ahead, or from main if there is none.
2. Merge the inputs in order with `--no-ff`.
3. Squash the result into **one commit** whose only parent is that base.

**Determinism:**

- Author and committer are the queue identity, dated at the request's `order` time, so the same inputs always give the same SHA.
- The message is `<name>[: <landing-note title>]`, followed by one `Input-Commit: <sha>` and one `Input-Branch: <branch>` trailer per input.

**Speculation:**

- The worker prepares up to `speculativeDepth` candidates ahead, each stacked on the one before.
- CI runs in `runnerSlots` slots.
- If a candidate's base is no longer the candidate ahead, or main, it is rebuilt.

**Append-only files:** files listed as `appendOnly` (dated `- YYYY-MM-DD` log lines) merge by union, so that records two machines both append to never stop a request.

### CI and promotion

- **Running CI:**
  - CI runs the **installed** runner (not the candidate's copy) on the exact candidate, in its own process group so cancel can stop it.
  - Status moves through `queued → running → passed | failed`.
  - A duplicate push never resets existing evidence, and an interrupted run becomes `failed`.
- **Promotion** requires all of:
  - `ciExitCode == 0` and status `passed`;
  - the request's pins are unchanged;
  - the queue policy identity is unchanged (see [Policy upkeep](#policy-upkeep));
  - main equals the candidate's base;
  - the base itself passed CI.
- **How main moves:** by compare-and-swap, `git update-ref refs/heads/main <candidate> <base>`. The queue never force-pushes.
- **After a stop:** when the head request stops, the stack is rebuilt on main and the next request is tested at once.
- **Presubmit reuse:** if a [presubmit](05-ready.md#ready) already passed for the same tree, under the same installed policy, within `receiptMaxAgeHours`, the queue may skip the stages it covered. Enable this only after three real side-by-side runs gave the same verdict.

### Resubmit

- **Allowed from:** `conflict`, `failed` or `superseded`. New inputs must descend from the stopped inputs.
- **Place in line:** within `repairWindowMinutes` of the original `order`, the request keeps its place. Otherwise it goes to the back.
- **Crash safety:**
  1. Write a resubmit intent.
  2. Move refs in one transaction.
  3. Clear the intent.

  A crash in between is recovered on the next run. A failed recovery fails only that request.

### Cancel

- **Who and when:** only the owner machine, and only while the request is waiting or testing.
- **How:** write a marker, then signal CI's process group. The request becomes `superseded` with the reason "cancelled by its submitter".
- **Races:**
  - If promotion wins the race, the request records `cancelTooLate` and stays `landed`.
  - If the worker is busy, cancel prints "cancel pending".

### Retire

- **By the owner machine:** moves `failed` or `conflict` to `retired`.
- **By another machine:** only when no claim covers the request, and with a reason naming a landed request or the word `throwaway`.

### Takeover

A stopped request with no activity for `silenceMinutes` can be taken over. Takeover creates claim `refs/claims/queue/<name>` and branches `takeover/<name>/<n>` from the pins.

### Isolation

Optional, server-side drop-the-culprit for bundles of two or more inputs.

- **Refuse to start when:** the logs show OOM, full disk, a kill or a timeout; the exit code is not `1`; or the failures do not name exactly one input.
- **Phases:** `planned → probing → controlling → complete | refused | withdrawn`.
  1. Probe the suspect alone. It must reproduce the same failure signature.
  2. Submit the survivors as a control request.
  3. Drop the suspect only once the survivors land.
- **No promotion:** diagnostic requests never promote.
- **Client wins:** a resubmission by the client withdraws the automatic recovery.

### Policy upkeep

- **Policy files:** the files the queue installs and runs are its policy. The **policy identity** is a digest of the installed copies.
- **After a landing that changes them:**
  1. The worker writes `policy-pending`.
  2. It installs from the exact landed SHA, under the worker, admission and runner locks.
  3. It runs a canary: a no-op request through the full path.
- **On failure:**
  - Retry after `policyRetrySeconds`.
  - After the 3rd failure, write `policy.hold`, which refuses submissions and testing.
  - Restoring the last good policy is pre-authorised.

### Guards

Submit refuses when any of these is true:

- a freeze lock claim is held;
- inputs add duplicate sequence numbers in a numbered series (for example migrations or decisions);
- inputs touch items claimed by another machine;
- inputs contain commits from another machine's unlanded branch.

### Watching

`queue status NAME --wait` polls every `pollSeconds`.

- It exits `0` only on `landed`, `1` on another terminal state, and `75` on timeout or a signal.
- A watcher is never resubmitted to recover; it is rerun.

## Settings

| Setting | Default |
|---|---|
| `speculativeDepth` | 2 |
| `runnerSlots` | 1 |
| `repairWindowMinutes` | 60 |
| `pollSeconds` | 30 |
| `policyRetrySeconds` | 600 |
| `archiveDays` | 30 |
| `ciBudgetMinutes` | 20; a finding is recorded after 3 runs over it in a row |

## Scenarios

```
S-08-1  Exact candidate lands
Given  request R with inputs [A, B] and main at M
When   CI passes on candidate C (squash of A+B onto M)
Then   main moves M → C by compare-and-swap and R is landed

S-08-2  Main moved under a candidate
Given  candidate C built on M, and main moved to M' before promotion
When   promotion runs
Then   it refuses, C is rebuilt on M', and CI runs again

S-08-3  Deterministic squash
Given  the same inputs, base and order
When   the candidate is built twice
Then   both builds have the same SHA

S-08-4  Stack reconciled after a failure
Given  R1 (head) and R2 stacked on R1's candidate
When   R1 fails
Then   R2's candidate is rebuilt on main and tested next

S-08-5  Cancel loses the race
Given  R is promoting
When   queue cancel R runs
Then   R ends landed with cancelTooLate set

S-08-6  Resubmit keeps its place
Given  R failed 20 min ago and two requests were submitted after it
When   R is resubmitted with inputs descending from its old inputs
Then   R is ahead of both

S-08-7  Docs log lines never conflict
Given  two requests both append a dated line to an appendOnly log
When   both are stacked
Then   neither stops on conflict

S-08-8  Policy hold
Given  a landing changed policy files and the canary failed 3 times
When   a submit arrives
Then   it is refused with policy.hold
```

## Reference

The kit implements this part in [`queue.py`](../kit/grow/queue.py), [`queue_client.py`](../kit/grow/queue_client.py), [`queue_hosted.py`](../kit/grow/queue_hosted.py). Its scenarios are the tests in [`test_queue.py`](../kit/tests/test_queue.py).
