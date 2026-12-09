# 04 · Claims

## Problem

Two agents pick up the same work, or an agent dies holding work that nobody dares take. Saying "I'm on it" in chat is invisible to other machines, and so is an agent's silence.

## Adopt when

Two or more agents work at the same time, on one machine or several.

## Contract

### Identity

- **Machine ID:** `m-` followed by the first 12 hex digits of `sha256("<repo-salt>:" + <OS machine UUID>)`.
  - The raw UUID is never stored or printed.
  - `<repo-salt>` is a fixed string chosen once per repository.
  - The machine registry and nicknames are in [09](09-machines-and-notices.md#identity).
- **Session ID:** the first of these that is set:
  1. a `--session` flag;
  2. `GROW_SESSION`;
  3. the agent harness's own session ID;
  4. `checkout-<first 12 hex of sha256(top-level path)>`.

  It is cleaned to `[A-Za-z0-9_-]` and at most 64 characters.
- **Who holds a claim:** the **machine**. Any session on that machine may continue a claim (except a lock claim). The session only measures liveness.

### Refs

| Ref | Holds |
|---|---|
| `refs/claims/<id>` | A claim |
| `refs/claims/session/<session>` | A heartbeat |
| `refs/claims/queue/<name>` | A queue takeover claim ([08](08-queue.md#takeover)) |

- **Record ref:** each is an empty-tree commit whose parent is the current main and whose message is sorted JSON.
- **Claim ID:** `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, with no `..` and no `.lock` ending. `session` and `queue` are reserved.
  - A claim's ID is the ID of the work item it covers ([03](03-work-items.md)).
  - **Closed on main** means `<workDir>/closed/<ID>.md` exists on the remote main.
- **Lock claims:** IDs listed in `lockClaims` (for example `staging`, `queue-freeze`) are locks. They protect a shared resource, not a work item.

### Claim record

```json
{
  "by": "m-1a2b3c4d5e6f",
  "session": "s-42",
  "branch": "search-robustness",
  "note": "timeouts on large libraries",
  "since": "2026-12-09T10:15Z",
  "at": 1765275300,
  "paths": ["src/search"],
  "after": [],
  "orchestrator": "m-1a2b3c4d5e6f",
  "bundle": "search",
  "position": 1,
  "nudges": []
}
```

- **`orchestrator`:** the machine that will ship the claim. It defaults to the claiming machine.
- **Optional fields:**
  - `bundle`, `position` (an integer ≥ 1);
  - `previous`, `reason`, `previousSince` (set by takeover);
  - `nudges` (a list).
- **Nudge entry:** `{at, by, session, note, answer?, answeredAt?, answerNote?}`. `answer` is `keep` or `release`.
- **Heartbeat record:** `{session, by, at, dirty?, unpushed?}`.
  - `dirty`: the writing checkout has uncommitted changes.
  - `unpushed`: its branch has commits the remote branch lacks (compared with main when the branch is not on the remote).
  - Takeover relies on these two flags ([Takeover](#takeover)).

### Commands

| Command | Behaviour |
|---|---|
| `claim ID --branch B --note N [--paths P…] [--after X…] [--bundle NAME] [--position N]` | Creates the claim (see below) |
| `release ID` | Deletes it, leased on the read SHA |
| `list [--refresh]` | Shows every claim with state and liveness. Fetches `refs/claims/*`, cached for `claimListCacheSeconds`, with a fetch deadline of `min(3 s, networkSeconds)`. A failed fetch shows the last fetched claims with a warning |
| `heartbeat [--hook]` | Writes this session's heartbeat (see [Liveness](#liveness)). With `--hook` it always exits 0 |
| `nudge ID --note N` | Appends a nudge to a claim. Any session except the holding session may nudge, including another session on the same machine |
| `answer ID keep\|release [--note N]` | The holder machine answers the newest nudge. `keep` records `answer` and `answeredAt` and sets the claim's `at`. `release` deletes the claim, leased |
| `takeover ID --note N` | Takes a claim that is takeable (see [Takeover](#takeover)) |
| `transfer ID --to SESSION --note N` | The holder or orchestrator hands a non-lock claim to a named session. The new `by` is the machine in that session's heartbeat (unchanged if it has none), `at` resets, and the note is stored in `reason` |
| `adopt --from SESSION` | Moves every non-lock claim this machine holds under the old session to the current one, in one atomic push, and resets their `at` |
| `whoami` | Prints the machine ID, nickname and session. Its fetch deadline is `min(3 s, networkSeconds)` |

**`claim` behaviour:**

- It pushes with `--force-with-lease=refs/claims/<id>:`, so the first claim wins.
- It refuses an ID whose work item is closed on main.
- It warns, but proceeds, when `paths` overlap another live claim.
- Re-running it from the holding session (same machine and session) exits 0 and changes nothing. Any other holder makes it exit 1, naming the holder.

**Atomic moves:** a command that changes several claims at once (for example a bundle) uses `git push --atomic` with a lease on every ref.

**Network calls:**

- **Deadline:** each has a deadline (`networkSeconds`, default 60). A call that runs out of time exits `75`, safe to rerun.
- **Busy ref lock:** a call is retried once when git's error contains `Unable to create '….lock'`, `cannot lock ref` followed by `File exists` or `unable to create`, or `another git process` (case-insensitive).

### Liveness

- **Last activity:** the latest of these:
  - the claim's `at`;
  - its session's heartbeat `at`;
  - its branch tip's commit time on the remote. A tip dated more than 300 s in the future is ignored, and a branch already contained in main does not count.
- **Quiet:** a claim is quiet when its last activity is at least `silenceMinutes` ago.
- **Heartbeat writes:**
  - The harness calls `heartbeat --hook` on every prompt and tool use. Without hooks, the agent calls it in each step.
  - It does nothing unless this session holds a claim, which it knows from a local marker file.
  - It writes at most once every `heartbeatSeconds`, in the background, and records `dirty` and `unpushed` for its checkout.
  - It also prunes other sessions' heartbeats that hold no claim and are older than 24 h.
  - Long waits (for example waiting on the queue) heartbeat on every poll.
- **No manual keep-alive:** agents never keep a claim alive by hand.

### Takeover

**Verdict.** `takeover` first computes a verdict from what it can observe. A claim is **live**, and not takeable, if any of these holds:

- it is not quiet;
- the holder's machine reports a live agent or ship (through [notices](09-machines-and-notices.md));
- a live queue request uses its branch;
- queue status is unavailable (fail closed);
- the remote tip changed since the last fetch. A branch with no earlier local copy counts as unchanged;
- its session's last heartbeat reported `dirty` or `unpushed`, and the holder's machine is not known to be reachable. Unknown reachability counts as unreachable (fail closed).

**Aged nudge:** an unanswered nudge at least `silenceMinutes` old overrides only the first two conditions. It never overrides unpushed work, a queue request, a moved tip or unavailable queue status.

Otherwise the verdict is one of:

| Verdict | Condition | Action |
|---|---|---|
| `free` | The branch has no commits beyond main | Claim it fresh |
| `ship` | The tip has a hand-off or proof ([06](06-trees-and-handoff.md)): `refs/handoffs/<tip>` or `refs/proofs/<tip>` exists with the tip as parent. Only existence is checked here; ship's preflight checks validity | Ship it as is |
| `resume` | Anything else | Continue from the pushed tip |

**Rules:**

- **Quiet claims:** a claim quiet for `silenceMinutes`, with no live agent, ship or queue request, is takeable without asking.
- **Live claims:**
  - First nudge. If the nudge stays unanswered for `silenceMinutes`, the claim becomes takeable (within the limits of [Aged nudge](#takeover)).
  - A `keep` answer blocks takeover until a nudge newer than its `answeredAt` stays unanswered for `silenceMinutes`. Because `keep` also sets the claim's `at`, the claim is not quiet again for `silenceMinutes` either.
- **Lock claims** are never freed by time. Only a nudge unanswered for `silenceMinutes` frees one, even on the same machine.
- **Record keeping:** every verdict, `free` included, rewrites the claim:
  - `by` and `session` become the taker's; `since` and `at` reset; `nudges` is cleared;
  - `previous` is the old holder's machine ID, `reason` is the takeover note, `previousSince` is the old `since`;
  - every other field, including `bundle` and `position`, is kept.
- **Item note:** takeover appends `- YYYY-MM-DD: taken over from <machine> (<verdict>): <note>` to `<workDir>/open/<ID>.md` in the taker's working tree, if that file exists. It does not commit; the taker commits it with its next commit on the branch.
- **Unpushed work:** work that is not pushed is never taken. If the holder is unreachable with unpushed work, takeover refuses and tells the owner.

### Dependencies

`after` lists claim IDs, branch names or `migration-<n>`. A dependency is satisfied **only when main contains it**. Releasing a claim, or bundling a dependency as an unlanded input, does not satisfy it.

- **Claim ID:** resolves through that claim's `branch`. Once the claim is released its branch is unknown, so the entry is read as a branch name; if no such branch has landed it stays unsatisfied (fail closed).
- **Branch:** satisfied when main contains the remote branch's tip, or `refs/queue/landed/<tip>` exists ([08](08-queue.md)).
- **`migration-<n>`:** satisfied when main has a file in `migrationsDir` whose leading number equals `n`.

### Release on landing

When the queue lands a request ([08](08-queue.md)):

- **Pin first:** before moving main, it records each input branch's claim SHA and tip.
- **Release:** after landing, it releases each pinned claim that meets all of these:
  - not a lock;
  - its ref and tip are unchanged;
  - its branch is an input of this request;
  - its session has been quiet for `silenceMinutes`.
- **How:** each release is a compare-and-swap ref transaction.
- **Live sessions:** claims of live sessions are left alone and listed as pending. Pending release stops after 24 h.

## Settings

| Setting | Default |
|---|---|
| `silenceMinutes` | 60 |
| `heartbeatSeconds` | 300 |
| `networkSeconds` | 60 |
| `lockClaims` | `staging, queue-freeze` |
| `claimListCacheSeconds` | 60 |
| `migrationsDir` | `migrations` |
| `workDir` | `work/` (from [03](03-work-items.md)) |

## Scenarios

```
S-04-1  First claim wins
Given  two machines run claim X at the same time
When   both pushes reach the remote
Then   exactly one succeeds; the other exits 1 naming the holder

S-04-2  Closed item refused
Given  work item X is closed on main
When   claim X runs
Then   it exits 1

S-04-3  Heartbeat throttled
Given  this session holds a claim and wrote a heartbeat 100 s ago
When   heartbeat --hook runs
Then   no push happens

S-04-4  Heartbeat only when holding
Given  this session holds no claim
When   heartbeat --hook runs
Then   nothing is written

S-04-5  Branch activity counts
Given  claim X with at and heartbeat 2 h old, but its branch tip was committed 10 min ago
When   list computes liveness
Then   X is not quiet

S-04-6  Quiet and pushed → resume
Given  claim X quiet 61 min, no live agent or request, branch has 3 commits beyond main, no hand-off
When   takeover X runs
Then   it succeeds with verdict resume and records previous, reason, previousSince

S-04-7  Keep blocks takeover
Given  claim X with a nudge answered keep 30 min ago
When   takeover X runs
Then   it exits 1 until a newer nudge has aged 60 min

S-04-8  Lock not freed by time
Given  lock claim staging quiet for 5 h and no nudge
When   takeover staging runs
Then   it exits 1

S-04-9  Unpushed work protected
Given  claim X on an unreachable machine whose last heartbeat reported dirty work
When   takeover X runs
Then   it exits 1 and says the owner must decide

S-04-10 Dependency needs landing
Given  claim Y with after [X], and X is released but its branch is not in main
When   Y's dependencies are evaluated
Then   X is unsatisfied

S-04-11 Aged nudge does not override unpushed work
Given  claim X with a nudge unanswered for 61 min, and its last heartbeat reported unpushed work, and the holder's reachability is unknown
When   takeover X runs
Then   it exits 1 and says the owner must decide

S-04-12 Takeover keeps bundle and records the old holder
Given  claim X by machine A with bundle "search", position 2 and one nudge, quiet 61 min, branch with no commits beyond main
When   machine B runs takeover X --note "stalled"
Then   verdict is free; the claim has by B, previous A, reason "stalled", bundle "search", position 2 and no nudges

S-04-13 Network timeout is rerunnable
Given  the remote does not answer within networkSeconds
When   claim X runs
Then   it exits 75
```

## Reference

The kit implements this part in [`claims.py`](../kit/grow/claims.py). Its scenarios are the tests in [`test_claims.py`](../kit/tests/test_claims.py).
