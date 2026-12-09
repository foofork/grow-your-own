# Queue (part 08): implementation notes

Where the spec leaves a choice open, this is what the kit does and why. These are candidates for the next spec version; a rebuild in another language may choose differently and say so.

The self-hosted server operates directly on a bare repository. Its durable state is
`<bare>/grow-queue/`; only CI and merge worktrees use the system temporary directory.
It requires Python 3.10+, Git with worktree support, and a POSIX host
(advisory locks and process groups). The Python implementation has no dependencies.

The three modules can also run as `python3 -m grow.queue`,
`python3 -m grow.queue_client`, and `python3 -m grow.queue_hosted` from the kit.

Example configuration (commit it before the first submission):

```json
{
  "queueHost": "queue.example.invalid",
  "queueRepo": "/srv/grow/project.git",
  "queueCiCommand": ["python3", "scripts/check.py"],
  "appendOnly": ["docs/LOG.md"],
  "speculativeDepth": 2,
  "runnerSlots": 1
}
```

List the installed runner and its dependencies in `.grow/policy-files.json`, e.g.
`["scripts/check.py", "scripts/grow.py", "scripts/grow/__init__.py", ...]`.
List actual files; glob expansion is intentionally absent. With no manifest, all
Python modules in `kit/grow/` or `scripts/grow/`, plus their dispatcher, are selected.
Configuration and the manifest, when present, are always included in policy.
CI argument paths matching installed files resolve to their installed copies.
Installed package roots are first in CI's `PYTHONPATH`, and bytecode writes are
disabled. Complete installed queue packages also receive subsequent server calls.

```sh
python3 grow.py queue-client delivery FULL_SHA FULL_SHA --branches search import
python3 grow.py queue run-once --repo /srv/grow/project.git
python3 grow.py queue status delivery --wait --timeout 3600 --repo /srv/grow/project.git
```

For local transport use `queueHost: "local"`. The upload remote is `remote` (default
`origin`), and must point to the bare queue repository. A relative local `queueRepo`
is resolved against the client's checkout. SSH runs `python3 grow.py queue ...`;
the remote account must have that dispatcher in its command directory. OpenSSH's
shell-based protocol requires each argument to be POSIX-quoted, even though every
local subprocess uses an argument list and never enables a shell.

Run the worker on a timer at boot and 15 seconds after each completion. This module
implements a worker step, not timer installation. A step waits for its own CI batch,
prepares up to the configured depth, and runs no more than `runnerSlots` commands
concurrently. Submissions and cancellations remain independent of the worker lock.

The hosted adapter assumes main already requires its host's merge queue. It pushes
`bundle/<name>`, finds or creates one PR, lists ordered inputs in its body, and uses
`gh pr merge --auto --squash` to enter the configured queue. It does not duplicate
the host's CI or protection rules. Reusing the name with different inputs refuses;
survivor bundles use a fresh name.

## Decisions where the specification leaves choices open

1. **Wire metadata and input numbering.** Pins/uploads start at 1. Submit accepts
   `--branches`, `--owner`, `--resubmit`, and repeated `--override` reasons. Cancel,
   retire and takeover also accept `--owner` for the calling machine over SSH;
   takeover accepts `--session` (default environment session or `queue-server`). Missing
   branch labels become `input-1`, etc.; the client always supplies real labels.
   Trusted SSH callers supply their machine ID; it is not inferred from Git authors.
   Both full SHA-1 and SHA-256 commit IDs are accepted; SHAs must name commits.
2. **Main and initial evidence.** The server uses literal `refs/heads/main`, matching
   this spec, even if a checkout has another `mainBranch` setting. It tests main
   under installed policy before testing/promoting a request; it never invents a
   bootstrap pass. A failed/interrupted main run leaves requests blocked.
3. **Worker lifetime and slots.** CI is synchronous within a bounded `run-once`,
   with parallel slots, rather than a detached daemon. A failed/conflicted head is
   removed from the stack immediately; speculative conflicts remain blocked until
   they can be rebuilt on main. The iteration budget is based on admission count at
   entry, so continuously arriving work cannot keep one timer invocation alive forever.
4. **Squash metadata.** The identity is `grow queue <queue@example.invalid>`. Git
   dates have whole-second precision, so `order` is floored to seconds. The newest
   lexically sorted changed Markdown file under `notes/` with a heading supplies
   the optional title; its first heading is used. Trailers follow input order.
5. **Repair identity and window.** Repairs preserve cardinality and input positions;
   each new input must descend from its corresponding stopped input (equality is
   allowed). Dropping/reordering inputs needs a fresh request name. The repair
   window includes its boundary and is measured from the first `originalOrder`,
   never from failure time or a later repair. An explicit resubmit permits a new
   CI attempt on an identical candidate; ordinary duplicate uploads do not. Prior
   evidence remains in CI status history.
6. **Intent recovery.** Initial submit also uses the resubmit journal. Recovery
   recognises both pre-transaction and post-transaction crashes, and then writes
   the new record and clears the old cancellation marker. Lease failure marks only
   that request failed. Promotion is journalled by `promoting`, with idempotent
   archive/marker finalization after a main compare-and-swap.
7. **Append-only interpretation.** Union applies only when both sides retain all
   original lines and have identical non-dated content. Complete dated lines are
   deduplicated, preserving our order then the incoming order. Identical skeletons
   also permit add/add logs. Deletions and prose edits retain ordinary conflicts.
8. **Policy selection and identity.** The manifest accepts either an array or
   `{"files": [...]}`. Paths must be relative regular files. Identity covers names,
   exact blob bytes and executable modes, including config/manifest. Policy inputs
   ship alone unless an explicit 1–300 character override reason is recorded.
   Bare config loading follows shared defaults/environment conventions; list
   overrides accept comma-separated entries or JSON arrays.
9. **Canary and rollback.** After installing an exact landed snapshot under all
   locks, main is checked under the new policy and a fresh no-op child is built and
   checked. It verifies main/base evidence and never advances main or marks inputs
   landed. The internal `_canary` command runs a complete installed queue package
   when available. Any install/check/canary failure restores the last good bytes,
   retries after `policyRetrySeconds`, and writes `policy.hold` on failure three.
   Pending policy refuses submissions as well as ordinary testing. Hold is not
   silently cleared; an operator must repair policy and explicitly clear the hold.
   Installation stages a complete directory before replacement; a pending policy
   never receives ordinary server calls. Canary execution always imports a fresh
   process, including when its parent was itself launched from installed policy.
10. **Cancellation races and signals.** Cancellation first writes a durable marker;
    process groups receive SIGKILL so an ignoring child cannot hold a slot. Admission
    serializes cancellation against the promotion transaction. A request already
    promoting is completed if its preconditions still hold; cancellation then
    records `cancelTooLate`. Cancellation observed after landing also records it.
    SIGINT/SIGTERM stop worker CI, retain failed evidence, and return 75.
11. **Watching.** `--timeout` is seconds, with a default of `queueWaitMinutes=240`.
    Terminal state is checked before the deadline. Signals/timeouts return 75;
    rerunning a watcher does not submit anything. `--active` filters list results.
12. **Retirement.** Only failed/conflict requests retire, including for a foreign
    machine. Any queue/branch/path claim covers a request. Foreign retirement needs
    no such claim and either a complete landed request name or the word `throwaway`
    in its nonempty reason; substring matches do not count.
13. **Takeover.** Stopped means failed/conflict/superseded. Silence includes request
    transitions, covering claims, heartbeats, and nonfuture branch-tip activity.
    Takeover claim and 1-based branches are created together, absent-only, and then
    the request owner is updated. Existing item claims remain subject to part 04.
14. **Numbered series.** Numeric filename prefixes followed by `-`, `_`, or `.` are
    reserved within each directory, independent of zero padding. ISO date prefixes
    are not sequence numbers. Existing unrelated duplicates do not block new work;
    adding a different path with a reserved number refuses, including number reuse
    by rename. All directories are checked rather than guessing migration folders.
15. **Foreign ownership evidence.** Claims, tip-bound handoffs/proofs, and other
    queue requests establish machine ownership. Unlanded history intersections
    refuse submission. Histories covered by landed input markers are excluded,
    which matters because squash landing does not preserve input ancestry. Git
    author names and addresses are never used to infer machine ownership. A queue
    takeover claim also authorizes the exact input histories pinned when taken.
16. **Optional recovery optimizations.** Automatic culprit isolation and presubmit
    reuse are disabled. The queue always runs its configured exact-candidate CI;
    no unearned receipt reuse or automatic survivor promotion occurs. A client
    repair withdraws a pre-existing isolation record if one is present.
17. **Retention and timing findings.** Archives age from recorded landing time;
    input-landed markers and request history stay durable. CI budget streaks count
    completed executions, including main/canary, and exclude cached evidence reads.
    Three successive over-budget executions record a finding without killing CI.
18. **Hosted transport.** The host must already require a merge queue; the adapter
    requests auto squash merge and leaves admission/CI to the host. It looks up an
    existing PR before creating one, accepts an already merged PR, refuses a closed
    PR, and requires a fresh bundle name when input content changes.

The protected dispatcher and shared modules were not edited by this implementation.
No shared-helper change is required for these modules. When integrating part 04
across machines, replace its existing `queue_uses_branch` stub with a read-only
`status --active` query that returns `None` when the queue is unreachable, so its
takeover logic retains the specified fail-closed behavior.

