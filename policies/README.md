# Policies

The [spec](../spec/00-overview.md) says what the system must do. These cards say **how we chose to run it**, and why. Each one came from a real incident in a private app built by one person with a fleet of agents, during late 2026.

Adopt a card, adjust its setting, or skip it. The reason is there so you can judge whether it applies to you.

**Card format:**

- **Rule:** what to do.
- **Why:** the incident that taught it.
- **Cost of ignoring:** what you pay if you skip it.
- **Setting:** the setting and its default.
- **Suits:** which machine profile it fits.

**Profiles:** `constrained` (a 16 GiB laptop), `workstation` (32–64 GiB), `ci-rich` (dedicated CI capacity). See [10 · Resources](../spec/10-resources.md#settings-and-profiles).

---

## Balance

### P-01 · Product over tooling, once the flow works
- **Rule:** after the core flow lands work reliably, build tooling only when it blocks a landing. Everything else is product time.
- **Why:** tooling improvements reached diminishing returns while product work waited.
- **Cost of ignoring:** agent slots spent polishing the pipeline instead of the product.
- **Setting:** next-up order puts product before tooling (`rest` expansion).
- **Suits:** all.

### P-02 · A waste fix must save minutes, not seconds
- **Rule:** fix waste in the pipeline only when it saves minutes per landing.
- **Why:** a 30–45 s per-ship de-duplication was rejected as not worth its complexity. Fixes saving 7–20 min were taken.
- **Cost of ignoring:** complexity with no payoff.
- **Setting:** none.
- **Suits:** all.

### P-03 · Research and prototypes never block a landing
- **Rule:**
  - Research notes, media and prototypes are classified so they never trigger full checks.
  - Secret and privacy scans still run, cheaply.
- **Why:** 440 MB of research media slowed every scan, and moving docs forced full re-checks.
- **Cost of ignoring:** CI time, and receipts invalidated for nothing.
- **Setting:** scope rules ([05](../spec/05-ready.md#scope)).
- **Suits:** all.

### P-04 · Decide technical calls; ask only on taste, money, keys or law
- **Rule:**
  - Agents decide calls that have a clear technical answer, and record the reason.
  - They ask the owner only about taste, spending, credentials, refusals or legal questions.
- **Why:** waiting on the owner for routine calls stalled momentum.
- **Cost of ignoring:** idle agents and an overloaded owner.
- **Setting:** none.
- **Suits:** all.

### P-05 · One measured recommendation, on a proven path
- **Rule:** when choosing an approach, check your own history first and bring one recommendation backed by numbers. No experiments on the delivery path.
- **Why:** an untested pipeline change bounced back and had to be redone.
- **Cost of ignoring:** rework.
- **Setting:** none.
- **Suits:** all.

## Quality

### P-06 · Optimise, never weaken tests
- **Rule:** fix a slow test by profiling and optimising it. Never raise a timeout, add retries or loosen an assertion.
- **Why:** a conversion test hit a production time limit. A bigger timeout would have hidden a real slowdown.
- **Cost of ignoring:** slowness that hides in the test suite and surfaces in production.
- **Setting:** none (policy).
- **Suits:** all.

### P-07 · Corrections become checks
- **Rule:**
  - A correction given twice becomes a lint rule, script or ratchet.
  - Ratchets only shrink.
  - Formatting is fixed automatically.
- **Why:** the same review comments repeated across agents and weeks.
- **Cost of ignoring:** drift, and review time spent on the same mistakes.
- **Setting:** ratchets ([01](../spec/01-instructions.md#ratchets-optional)).
- **Suits:** all.

### P-08 · Capture only combinations that can differ
- **Rule:**
  - Visual and device checks cover only the OS, device and theme combinations that a change can actually affect.
  - The newest OS is the default; an older one only when it can differ.
- **Why:** full capture matrices were the costliest check, and crashed a laptop.
- **Cost of ignoring:** hours of matrices, and machine crashes.
- **Setting:** per-change capture matrix.
- **Suits:** constrained.

## Delivery

### P-09 · One ready run per bundle
- **Rule:**
  - Package agents run focused checks and hand off.
  - The shipper runs [ready](../spec/05-ready.md) once on the ordered bundle.
- **Why:** agents proving their own branches duplicated ~45-minute runs that the ship then repeated.
- **Cost of ignoring:** the heavy slot used twice for every landing.
- **Setting:** the launcher refuses hand-off briefs that name the ready command.
- **Suits:** all.

### P-10 · About three branches per request, no limit on items per branch
- **Rule:**
  - Bundle up to ~3 branches per request.
  - Put many related items in each branch.
- **Why:** with an ~18% presubmit failure rate, larger bundles failed too often. The right batch size follows the failure rate.
- **Cost of ignoring:** combined runs fail, and everything in them waits.
- **Setting:** `gatherCap = 3`. Raise it as the failure rate drops.
- **Suits:** all.

### P-11 · Fewer, bigger branches
- **Rule:** group related work in one branch and one tree, instead of many small ones.
- **Why:** each full check took about 40 minutes and ran serially. Every extra branch added a full wait.
- **Cost of ignoring:** waits multiply. Agents re-read the same code, and fight over the same files.
- **Setting:** none.
- **Suits:** constrained; still good elsewhere.

### P-12 · Drop the culprit, land the rest
- **Rule:** when a bundle fails because of one input, remove that input and its dependants, and land the rest after one rerun.
- **Why:** whole bundles reran for one bad input.
- **Cost of ignoring:** good work waits on bad work.
- **Setting:** `--auto-drop` ([07](../spec/07-bundles-and-ship.md#drop-the-culprit-land-the-rest)).
- **Suits:** all.

### P-13 · Fail fast before submitting
- **Rule:** run the fast local tier before anything reaches the shared CI.
- **Why:** three ~25-minute server runs failed on mistakes a local check would have caught.
- **Result:** with full local checks before submitting, the server time wasted on failed runs fell by about four fifths.
- **Cost of ignoring:** wasted server runs.
- **Setting:** the queue requires a pre-queue receipt.
- **Suits:** all. Cheaper than more hardware.

### P-14 · Report every failure in one pass
- **Rule:** independent checks all finish; a failure stops only the checks that depend on it.
- **Why:** seven ~100-minute ready runs in a row each reported just one failure.
- **Cost of ignoring:** serial reruns.
- **Setting:** ready's dependency-aware runner ([05](../spec/05-ready.md#ready)).
- **Suits:** all.

### P-15 · The exact candidate is the final judge
- **Rule:**
  - Local caches may skip local steps, but never admit a request.
  - Only CI on the exact candidate admits.
- **Why:** local machines differ from CI in toolchain, services and load. The owner ruled that only the exact-candidate run counts.
- **Cost of ignoring:** unproven landings.
- **Setting:** local cache lifetime 24 h, local use only.
- **Suits:** all.

### P-16 · Test the merge, not the branch
- **Rule:** prove the bundle merged onto current main, not each branch alone.
- **Why:** even with full per-branch checks, a third of the remaining server failures came from combining branches: main moved under them, or registries and export lists clashed.
- **Cost of ignoring:** "green" branches that break main.
- **Setting:** ready's conflict scan and trial merge.
- **Suits:** all.

## Resources

### P-17 · Admission reads live machine state, not proxies
- **Rule:** decide starts from measured memory, disk, load, pressure and swap. Never from agent counts, labels or records.
- **Why:** false blocks came from counting other projects' agents, and from guessing workload from item labels.
- **Cost of ignoring:** idle capacity, or overload.
- **Setting:** profile floors ([10](../spec/10-resources.md#settings-and-profiles)).
- **Suits:** all.

### P-18 · Serialise memory peaks; earn the second slot
- **Rule:**
  - Heavy checks run behind a lock with one slot.
  - A second slot is earned only from measured solo runs.
- **Why:** two kernel panics on a 16 GiB laptop, on consecutive days.
- **Cost of ignoring:** crashes, and lost work.
- **Setting:** 1 slot. 2 at ≥ 22 GiB with 3 solo samples.
- **Suits:** constrained = 1; a workstation earns 2.

### P-19 · Cap agents by memory and workload
- **Rule:** with simulator or device work, run one agent. With web-only work, two on a 16 GiB machine. Stop launching when swap passes ~10 GiB.
- **Why:** a crash with three agents and a simulator running.
- **Cost of ignoring:** kernel panics.
- **Setting:** `maxAgents` is a ceiling; admission decides.
- **Suits:** constrained.

### P-20 · Resuming respects the cap
- **Rule:** resuming a stopped agent goes through admission, like a launch.
- **Why:** a resume made four agents against a cap of three.
- **Cost of ignoring:** over-subscription.
- **Setting:** none.
- **Suits:** all.

### P-21 · Clean up finished trees automatically, never destructively
- **Rule:**
  - Remove exited, clean, pushed, finished trees when disk runs low.
  - Treat unknown state as alive.
  - Remove helper trees as soon as their commits are merged.
- **Why:** the disk repeatedly fell below the reserve. Once, 12.5 GB of leftover helper trees stalled a ready run.
- **Cost of ignoring:** blocked ships.
- **Setting:** `treeComfortGiB`.
- **Suits:** constrained.

### P-22 · Never clear caches you did not create
- **Rule:** the sweep touches only this system's own temp files and cache roots.
- **Why:** a disk cleanup proposed clearing a shared language build cache that other work relies on. The owner refused: free your own space, or report.
- **Cost of ignoring:** you slow down everything else on the machine.
- **Setting:** sweep allowlist.
- **Suits:** shared workstations.

### P-23 · A full disk on a server means investigate, not prune
- **Rule:** treat a disk-low stop on shared infrastructure as runaway growth, and find its cause.
- **Why:** repeated disk-low stops turned out to come from a server volume allocated at a third of its disk. Pruning would only have hidden that.
- **Cost of ignoring:** the same stop, again.
- **Setting:** cache cap and age.
- **Suits:** ci-rich.

## Coordination

### P-24 · Silence is not death; take over only pushed work
- **Rule:**
  - A quiet claim is takeable only when nothing on its machine is alive and its work is pushed.
  - Unpushed work is reported to the owner, never taken.
- **Why:** work was nearly duplicated, and nearly lost, on claims that only looked abandoned.
- **Cost of ignoring:** lost or duplicated work.
- **Setting:** `silenceMinutes = 60`; locks are exempt.
- **Suits:** multi-machine.

### P-25 · Fill free slots automatically
- **Rule:** a timer launches the next ready package from the next-up list whenever a slot is free.
- **Why:** machines sat idle overnight with nobody awake to launch work.
- **Cost of ignoring:** empty slots for hours.
- **Setting:** fill timer; idle-slot alert after 120 s.
- **Suits:** all.

### P-26 · Push notices, never poll, never relay through remote control
- **Rule:** deliver nudges and outcomes over a self-hosted push stream.
- **Why:**
  - A missed nudge cost 68 minutes.
  - Remote-control relays slowed the machine and widened the attack surface.
- **Cost of ignoring:** silent stalls.
- **Setting:** `beatSeconds = 240`, `graceSeconds = 600`.
- **Suits:** multi-machine.

### P-27 · Watchers never fail silently
- **Rule:** bound every remote call, and turn errors into visible events.
- **Why:** watchers went silent for 1–3 hours while hand-offs waited unseen.
- **Cost of ignoring:** unseen hand-offs.
- **Setting:** `watchSeconds = 20`, 3 attempts.
- **Suits:** all.

### P-28 · Unblock the scarcest machine first
- **Rule:** work that a scarce machine waits on (the only machine with a simulator or GPU) ships first.
- **Why:** the scarce machine idled while shared prerequisites queued behind other work.
- **Cost of ignoring:** the most expensive capacity sits idle.
- **Setting:** next-up order.
- **Suits:** multi-machine.

### P-29 · Keep paperwork minimal
- **Rule:** when something causes friction, fix the setup rather than writing about it. Records exist for the next agent, not for show.
- **Why:** write-ups about friction piled up while the friction stayed.
- **Cost of ignoring:** agents writing instead of fixing.
- **Setting:** none.
- **Suits:** all.

### P-30 · Hold a sound design under pushback
- **Rule:** when challenged, find the actual flaw. If there is none, defend the design.
- **Why:** the owner asked that designs be defended on their merits, not reversed just to agree.
- **Cost of ignoring:** churn.
- **Setting:** none.
- **Suits:** all.
