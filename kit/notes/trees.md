# Trees and hand-off (part 06): implementation notes

Where the spec leaves a choice open, this is what the kit does and why. These are candidates for the next spec version; a rebuild in another language may choose differently and say so.

## Spec ambiguities and decisions

1. **Package resolution and explicit IDs.** Package membership comes from fresh
   main's simple item front matter: matching `plan`, `who: agent`, `state: open`,
   and dependencies closed on main. Explicit IDs may lack an item file, as the
   claims interface permits; when files exist their readiness and package are
   checked. Explicit IDs cannot split a known package between local trees.
   Unknown dependency types stay blocked; no decision-tracker format is invented.

2. **Configured branch naming.** The unspecified alternate branch setting is
   `branchTemplate`, defaulting to `{name}`; `--branch` overrides it. Existing
   local or pushed branches are refused at launch. Main is never a package branch.

3. **Workspace contents and dependency installs.** Docs uses cone-mode sparse
   checkout of `docs`, `scripts`, `work`, `.grow`, and root files. `docsPaths`
   overrides the directories. Code is a full checkout; optional `treeSetup` is
   one argument list for dependency preparation, with `treeSetupSeconds` default
   600. No installer is guessed, and docs never runs it. Fast checks must supply
   their own required tooling, consistent with the existing ready runner.

4. **Brief budget and command detection.** Read `briefWords` from
   `.grow/budgets.json`, default 1600; oversize briefs are refused rather than
   truncated. The same cap covers generated resume/fallback prompts. Hand-off
   briefs reject `grow ready`, path-qualified `grow.py ready`, and
   `python -m grow.ready`, including continued lines, with the original line
   number. Ordinary prose containing the word ready is allowed.

5. **Self-submit eligibility.** `--role self-submit` requires a nonblank
   `--reason` attesting why a solo shipment or urgent fix is needed. The reason is
   recorded; urgency is not guessed from prose or an unsupported tracker schema.

6. **Harness configuration and prompt transport.** Accept an ordered JSON list
   or an object with a `tools` list. Optional entry fields `model` and `effort`
   default to an empty model and medium effort. The complete prompt is a UTF-8
   file passed on stdin; `{brief_file}` additionally exposes its path. Every
   substitution stays within one argv element. A configured resume argv continues
   the latest session in the package directory; omitting it starts a fresh session
   with all context. Unsupported effort flags are omitted from that tool's data.
   The default data lives beside the adapter, with a repository override at
   `.grow/models.json`; no vendor cases exist in the Python adapter.

7. **Watch and fallback behavior.** `agents --watch` performs one watch pass for
   a host timer. It examines the last 64 KiB of each exited attempt's log and
   advances one entry in configured order after a usage limit. A live or unknown
   process, dirty tree, missing remote tip, or local/pushed tip mismatch refuses a
   restart. It never resets unpublished work. The original brief, progress note,
   and continuation message are supplied; fallback always starts a fresh session.
   Missing progress notes are stated explicitly. A changed tool name at the
   stored position refuses fallback; ordinary non-limit failures are not retried.

8. **Meaning of fast source checks.** Use guards for both blobs and commit
   messages, plus every fast check selected by ready's scope/plan functions on
   the temporary merge with freshly fetched main. No server tier or full proof
   runs, and no proof receipt is issued. Optional fast checks are mandatory at
   this boundary; missing or failed prerequisites refuse publication. Without a
   checks plan, guards still run. Independent findings are reported together.

9. **One hand-off per branch versus a tip-keyed namespace.** Publication creates
   or updates the new tip ref and deletes old refs for that branch in one leased,
   atomic transaction. A tip ref already belonging to another branch is refused
   rather than overwritten. Resume, added items, fallback, and folded helper
   cleanup withdraw the branch's refs before new work. Ref updates racing with
   publication or withdrawal fail safely and can be retried.

10. **Unknown processes and interrupted reclamation.** Use process working
    directories from `/proc`, or `lsof` where available, and separately check the
    recorded PID. An unreadable process table keeps the tree. Stopping signals
    only a known child or an identity-verified process group. Reclamation uses
    `git worktree move` into `.reclaiming`, persists that recovery path, then
    rechecks process state and cleanliness before deletion. Corrupt records are
    reported and never reclaimed. Unrecorded worktrees are reported, including
    the primary checkout, and are never deletion candidates.

11. **Landing cleanup, claims, ownership and helpers.** Retired records live in
    `<common>/grow/retired/` with retry state. Cleanup protects dirty work as well
    as running processes. Local branch deletion uses a verified contained tip and
    a compare-and-swap ref deletion; remote deletion additionally requires this
    machine's ownership. Claims remain for part 04's pinned, quiet-session landing
    release rules. Landed or unreferenced proof/hand-off receipts and associated
    step receipts are pruned. A helper record's `helperOf` names its parent agent;
    cleanup accepts containment in that parent's package branch without waiting
    for main. Cleanup failures return 4 and name the step; retries are idempotent.

12. **Disk reserve and ordering without a hand-off time.** Interpret reserve as
    volume size times `diskReservePct` (default 5), plus `treeComfortGiB` (default
    4). `sweep(cwd, free_bytes=...)` permits deterministic resource tests. Sort by
    hand-off time, using `startedAt` for a landed tree without a hand-off. A budget
    sweep keeps branch, claim and agent records and saves the progress note. A
    reclaimed package can recreate its checkout from its unchanged pushed branch.

13. **Part 10 integration.** `host_admission(ctx)` is replaceable and can run an
    `admissionCommand` argument list. The local fallback checks disk, load,
    available-memory counters when supplied by the OS, and live tree processes
    against `maxAgents`, treating unknown processes as live. Local creation and
    resume operations are serialized. The directory lock fails closed after an
    interrupted owner; full FIFO waiting, memory-pressure/swap policy and timers
    belong to part 10 and are not represented as a complete resource controller.

14. **Unspecified command forms.** Added work is `agents add NAME --item ID...`
    or `resume NAME MESSAGE --item ID...`. Budget reclamation is `cleanup --sweep`;
    plain `cleanup [NAME...]` handles landed agents and contained helpers. The
    callable `withdraw(branch, ctx)` is the integration point for another folding
    command. `--friction` is mandatory and nonblank; `none` is an explicit value.

15. **Integration.** Bootstrap copies the JSON defaults with the modules. `fill --apply` starts agents through `launch` (setting `fillLaunch`, default `agents`; `claim` only claims). Launch uses the part 10 admission when present (setting `admission`, default `live`; `count` checks only `maxAgents`). Claims list still checks proof and hand-off refs by ancestry only; the trees commands validate their payloads.

16. **Failed launches and reuse of names.** A record precedes claim/tree/start
    side effects so interrupted or failed starts remain discoverable. Known
    claim/readiness conflicts are checked first. Once side effects may have
    happened, keep the record, tree and claims for inspection and recovery instead
    of deleting possibly acquired work. Active and retired agent names are
    reserved; do not silently reuse a name or overwrite its history.

