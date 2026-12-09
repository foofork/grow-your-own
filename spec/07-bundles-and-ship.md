# 07 · Bundles and ship

## Problem

Each CI run has a large fixed cost: setup, builds, installs and end-to-end suites cost about the same for one branch as for three. Ten agents landing one by one means ten runs and hours of waiting. A single failure in a batch should not throw away the rest.

## Adopt when

CI time, not writing code, decides how fast work lands.

## Contract

### Ship

```
ship NAME [BRANCH…]
  [--bundle B] [--without BRANCH] [--only --reason R]
  [--resubmit] [--auto-drop | --no-drop]
  [--after PATH|REQUEST] [--after-timeout MIN]
  [--follow | --no-follow] [--stop NAME]
```

`ship` takes ready or handed-off branches, proves them together once, and submits them as one request.

1. **Preflight**, before any check. Refuse if any of these is true:
   - `NAME` is already used by a request;
   - an input's pushed history was rewritten since its hand-off or proof;
   - `--resubmit` is given and no stopped request has this name;
   - the queue's own guards would refuse (see [08](08-queue.md#guards)).
2. **Gather.**
   - With branch arguments, use them in the order given.
   - With `--bundle B`, use the claims whose `bundle` is `B`, ordered by `position`.
   - With neither, gather pushed `ready` or `handed off` inputs held by this machine, in dependency order, up to `gatherCap`. An explicit list may exceed the cap.
   - Each input needs a valid hand-off or proof at its pushed tip.
3. **Base.** Fetch main once. All later steps use that fetched SHA.
4. **Ready.** Run [ready](05-ready.md) once on the ordered bundle. The bundle proof's `head` is the deterministic trial-merge commit (fixed identity and dates, [05](05-ready.md#ready)), and its record carries `inputs`, the input tips in order.
5. **Verify.** Map the proof back to its inputs: recompute the trial merge of `inputs`, in order and under the same branch names, onto the proof's `base`. The result must equal the proof's `head`, and `inputs` must equal the gathered tips. Otherwise refuse.
6. **Submit.** Push each input (not the trial-merge commit) to `refs/queue/inputs/<NAME>/<n>`, then submit `NAME` with the input SHAs ([08](08-queue.md)).
7. **Follow.** Wait for the outcome (with `--follow`, the default), heartbeating claims on each poll. On `landed`, run [cleanup](06-trees-and-handoff.md#cleanup).

**Detached run:** ship runs detached from the terminal, in its own checkout of main (`<common>/grow/ship/<NAME>`), logging to `<common>/grow/ship/<NAME>.log`. `--stop NAME` ends it.

**Exit codes:**

| Code | Meaning |
|---|---|
| `0` | Landed |
| `1` | Refused, or failed with a verdict |
| `2` | Host problem |
| `4` | Landed, but cleanup is incomplete |
| `75` | The follower was interrupted. The request keeps going; rerun with `--follow` |

### Request size and order

- **Bundle by default:** a single-branch request needs `--only --reason R`, and the reason is recorded.
- **No line limit:** CI time limits delivery, not diff size. Generated files and lock files do not count.
- **Order:** inputs go in dependency order. An input's `after` dependencies ([04](04-claims.md#dependencies)) must be earlier inputs or already on main.

### Inputs that ship alone

These form a request with no other inputs. Both the client and the queue enforce it:

- **The queue's and ship's own code:** the files the queue installs and runs. They are listed in `.grow/policy-files.json` and derived from the installer.
- **Kinds listed in `aloneKinds`** (for example database migrations).
- **Benchmark inputs:** files whose change invalidates performance baselines.

`--override "<reason>"` (at most 300 characters) lets an alone input travel with others. The override is recorded in the request.

### Drop the culprit, land the rest

- **When:** a bundle fails ready or CI, and `--auto-drop` is set or the queue offers isolation ([08](08-queue.md#isolation)).
- **Who is guilty:**
  - Every failure's first error line must name files changed by **exactly one** input.
  - If more than one input is named, stop with: `failures span inputs; inspect main health`.
- **Dropping:** the culprit leaves the bundle, along with any inputs stacked on it. Their claims and branches are kept, and the claim holder gets a notice.
- **Rerun:** one complete ready run on the reduced bundle follows, then submit.
- **Stop instead of dropping when** the bundle contains an `alone` kind, or a survivor depends on the dropped input.
- **Main may be broken:** the same check failing on two unrelated requests means main is the problem. Stop submitting and fix main alone.

### Announcements (optional, multi-machine)

When several machines ship at once, a ship may publish an announcement so others can see what will land soon:

- **Record:** `{name, inputs[], files[], machine, at}`, held under a lease.
  - The lease lasts `announceTtlSeconds`, renewed every minute, and is judged by arrival time at the server.
  - Paused time (for example a paused VM) is not counted.
  - An announcement may not be held for more than 2 h without submitting.
- **Amendments** may only drop inputs, keeping their order.
- **Information only:** the queue never waits for an announcement. Others use them to avoid overlapping files ([09](09-machines-and-notices.md), notice `ahead:<branch>`).

### Waiting on a dependency

`--after PATH` waits until a path or glob exists on main. `--after REQUEST` waits until that request has landed.

- Polls every `afterPollSeconds`, until `--after-timeout` (default 240 min).
- Unknown or retired request names stop at once.
- **After the wait:** merge main into each input. Conflicts on lists configured as append-only (for example a migration index) resolve automatically; any other conflict stops the ship.

## Settings

| Setting | Default |
|---|---|
| `gatherCap` | 3 |
| `announceTtlSeconds` | 300 |
| `afterPollSeconds` | 60 |
| `afterTimeoutMinutes` | 240 |

## Scenarios

```
S-07-1  Single branch needs a reason
Given  ship NAME A with no --only
When   ship runs
Then   it exits 1 asking for --only --reason or more inputs

S-07-2  Migration ships alone
Given  bundle [A, M] where M adds a migration
When   ship runs without --override
Then   it exits 1 in preflight naming M

S-07-3  Rewritten input refused
Given  A was handed off at X, then force-pushed to Y not descending from X
When   ship runs
Then   it exits 1 in preflight before any check

S-07-4  Ready once
Given  bundle [A, B, C] all handed off
When   ship runs
Then   ready runs exactly once, on A+B+C merged onto the fetched main

S-07-5  Drop the culprit
Given  bundle [A, B, C] where ready fails with errors naming only files changed by B, and C does not depend on B
When   ship --auto-drop runs
Then   B leaves, its claim and branch remain, ready runs once on [A, C], and [A, C] is submitted

S-07-6  Ambiguous failure stops
Given  a failure whose first error names files from A and C
When   ship --auto-drop runs
Then   it exits 1 with "failures span inputs; inspect main health" and drops nothing

S-07-7  Follower interrupted
Given  a submitted request
When   the ship follower is killed
Then   the request continues; ship NAME --follow resumes following; the request is never resubmitted to recover
```

## Reference

The kit implements this part in [`ship.py`](../kit/grow/ship.py). Its scenarios are the tests in [`test_ship.py`](../kit/tests/test_ship.py).
