# Bundles and ship (part 07): implementation notes

Where the spec leaves a choice open, this is what the kit does and why. These are candidates for the next spec version; a rebuild in another language may choose differently and say so.

## Spec ambiguities and decisions

1. **Author order versus dependency order.** Default gathering sorts independent
   inputs by the tip's integer Git author timestamp, then branch name. Explicit
   `after` dependencies and ancestry stacks take precedence. No author identity is
   read. Explicit branch order is preserved and invalid dependency order refuses.
   Part 07's earlier-input allowance applies to shipping; it does not change part
   04's stricter rules for acquiring claims.

2. **Ownership and proof-only discovery.** Default gathering uses claims whose
   orchestrator is this machine, plus this machine's branch-labelled hand-offs.
   A proof-only branch needs a claim for automatic discovery because existing
   proofs carry no branch label. An explicit branch may use a valid hand-off from
   another machine, subject to the queue's foreign-history guards. No ownership
   is inferred from Git authors. Bundle claims require positive positions; a
   position shared by different branches refuses. Explicit lists bypass the cap.

3. **Which evidence is valid.** Prefer a valid hand-off, independently of any
   invalid proof. Otherwise require an empty-tree proof record parented by the
   exact pushed tip and passing ready's receipt validator. Missing or stale
   evidence refuses; an unrecorded carried receipt is not invented. Retained
   branch-labelled hand-offs/proofs detect non-descending rewritten history,
   including when new evidence also exists. Unlabelled old proofs cannot be
   associated reliably with a rewritten branch; see the shared integration gap.

4. **Preflight without a dry-run queue endpoint.** Reuse `Queue.validate()` in a
   temporary shared-object bare snapshot with fetched refs, current request
   records, and temporary upload pins. This runs the actual guards before ready
   without submitting or modifying the server's admission state. Local policy
   hold/pending files are checked directly. Real submission repeats admission and
   guards to resolve races. SSH policy-hold visibility needs an API extension.
   Self-hosted mode refuses a main branch other than literal `main`, matching the
   existing queue rather than proving a different base.

5. **How to pin ready's inputs and base.** Call `ready.ready_in()` once with
   already-resolved `(branch, SHA)` pairs and the fetched base. Calling its CLI
   would fetch and resolve inputs again. Publish its proof normally, then perform
   a separate deterministic merge with those same labels, comparing base,
   ordered tips, head, tree, runner, toolchain, and passed commands. The separate
   merge runs no checks. Hooks, signing, rerere, merge logs, automatic stashing,
   and a user preference for no-fast-forward merges are disabled for temporary
   work. Input tips and evidence are checked again before submission.

6. **Alone-file configuration.** `aloneGlobs` is a mapping from kind to globs,
   enabled for kinds in `aloneKinds`. Migration additionally defaults to
   `<migrationsDir>/**`, overridable by `migrationGlobs`. `benchmarkGlobs`
   defaults to `benchmarks/**`. Changed item front matter is checked for an alone
   kind, including its previous contents on deletion. Policy files come from the
   existing queue's manifest/default selection across main and every input, so
   newly added installed modules are also protected. Deletions and both sides of
   renames count. A nonblank override of at most 300 characters is required to
   combine an alone input with others. The queue needs matching glob enforcement.

7. **First-error attribution and conflicts.** Parse ready's final `FAIL id: ...`
   summaries, ignoring progress lines. Every failure must name changed files
   owned by exactly one input, and all failures must identify the same input.
   Path boundaries prevent substring matches. A conflict with main can identify
   one culprit; a shared conflict refuses with the specified main-health message.
   A stacked branch's own changed paths are measured from its closest input
   ancestor, so unchanged inherited files belong to their original input.

8. **Scope and number of repairs.** Allow one complete survivor-ready rerun per
   invocation. Drop the culprit and ancestry descendants, retaining branches,
   hand-offs, and claims. A remaining input's declared dependency on any dropped
   input stops repair. Any alone input stops repair, even with an override.
   One surviving input is allowed with a recorded automatic-repair reason.
   Dropped claim holders receive ordinary durable claim nudges, published in one
   leased atomic update. No notice inbox is consumed by a detached run.

9. **Repeated failures and main health.** Store failing check IDs, ordered tips,
   and the frozen base in leased `refs/ship/failures/<name>` records. The same
   check failing at that base on requests with disjoint unlanded histories stops
   automatic submission as a main-health problem. Host failures and unattributed
   progress output do not become this evidence. No attempt is made to guess
   signatures from arbitrary log text.

10. **Reason metadata and single-input repairs.** The current queue schema has
    override reasons but no solo-reason field. Record `onlyReason`, `override`,
    ordered tips, dropped branches, and automatic-repair reason in both the local
    ship journal and leased `refs/ship/requests/<name>` record. Pass only actual
    overrides to queue admission: a solo reason must not bypass policy isolation.
    Hosted requests get the same durable git audit record; the adapter's PR body
    remains its existing ordered-input description.

11. **Detached lifetime, no-follow, and stop.** A separate worker owns the ship
    and log; the launching terminal waits for its exit code. `--no-follow` still
    waits for proof and submission, then returns 0 for accepted submission, the
    necessary exception to the exit table's landed-only description. A signal
    or `--stop NAME` returns 75 and stops only the identity-checked ship process
    group. It never cancels the independent queue request. Unknown live process
    identity refuses signalling. A stale PID alone is never authorization.

12. **Existing names and follower recovery.** An existing name without inputs,
    bundle selection, exclusions, or submission options resumes following; it
    never repeats ready or submit. An existing name with inputs refuses unless
    this machine owns a stopped request and explicitly uses `--resubmit`.
    Resubmit preserves input count/order and requires descendants. A CI survivor
    repair uses `<original-name truncated to 54 characters>-survivors`, retaining
    the old failed request. Reusing an occupied survivor name refuses. The
    original local journal redirects resumed following to that survivor request.
    Heartbeats refresh every selected claim-holder session on this machine on
    each poll; the ship does not impersonate a foreign holder.

13. **Dependency target grammar and timing.** An exact known request takes
    precedence. Otherwise a slash, dot, glob metacharacter, or existing root path
    denotes a path/glob. A bare unknown name is treated as an unknown request and
    stops immediately. This avoids silently waiting hours on a request typo.
    Terminal non-landed requests stop immediately; deadlines return 75. Default
    wait is 240 minutes with 60-second polling. External dependencies may remain
   pending during gathering only with `--after`; they must be satisfied after
   the wait, before ready. After waiting, freeze the final
    fetched base and merge it into every input before any full ready run.

14. **Append-only conflict resolution and local checkouts.** Reuse the queue's
    conservative dated-line union routine for configured `appendOnly` globs.
    Non-dated content changes, deletions, and other conflicts refuse. Build every
    merge before an atomic leased push, so a failed merge publishes no partial
    set. Replace old hand-offs in that same transaction, identifying the prior
   tips in the new records, and run full ready
    on the resulting bundle. Local package branches/checkouts are retained
    unchanged, avoiding changes beneath a working agent; stale local tips may
    require reconciliation before cleanup. No migration-index syntax is guessed.

15. **CI evidence and hosted behavior.** Local CI repair requires queue exit 1
    plus complete `FAIL id: first-error` summaries in its saved log. OOM/disk,
    interrupted, host, unknown, and unstructured failures stop. Hosted and SSH
    queues currently expose status but no attributable CI error lines; ship
    safely stops rather than guessing a culprit. Hosted mode uses only the
    existing hosted submit adapter and polls the PR until merged/closed or the
    follower deadline. Open PRs with failed checks remain pending under that API.
    See the adapter changes needed for complete hosted/SSH CI isolation.

16. **After landing.** Ship runs trees cleanup for managed input agents, then releases this machine's claims on each landed input, deletes its hand-off record, and deletes the branch locally and on the remote while it still points at the landed tip (leased, one ref at a time). A squash landing counts through `refs/queue/landed/<tip>`. Anything that could not be done is named and the exit is 4; work is never deleted on doubt.

17. **Announcements.** The specification makes announcements optional; none are
    published. No new server-arrival, VM-pause, or lease-expiry semantics are
    invented in the client. The notice system continues to receive claim nudges.

