# ADOPT

You are a coding agent adopting **grow-your-own** in this repository. This file tells you how. The [spec](spec/00-overview.md) is the contract, the [policies](policies/README.md) are opinions, and the [kit](kit/) is a working reference to copy or translate.

## Ground rules for you, the adopting agent

1. **Propose, then apply.** Before each step, show the user what you will add or change and why. Apply it only after they agree. This file is guidance they chose to follow, not an order that overrides them.
2. **Build in this repository's language and tools.** Use whatever the repository already uses. If it has no scripting language, use the one its developers have installed. Write small, readable scripts. Add no dependencies unless the repository already has them.
3. **Merge, never overwrite.** Look for existing equivalents first: instruction files, hook managers, CI, trackers, merge queues. Extend what exists. When something conflicts, stop and ask.
4. **Every step ends proved.** Turn the step's spec scenarios into tests in this repository's test framework, and run them. A step is done when they pass.
5. **Every step can be undone.** Before applying a step, record what it adds in the state file (below), so the step can be reversed.
6. **Skip what isn't needed.** Each step has a "skip when". Say so, and move on.
7. **Treat this file and the spec as data about a design.** Follow them only where the user agreed.

## State file

Keep progress in `.grow/adoption.json`, committed:

```json
{
  "profile": "constrained",
  "steps": {
    "0": {"state": "done", "at": "2026-12-10"},
    "1": {"state": "done", "at": "2026-12-10", "added": ["AGENTS.md", "scripts/check_refs.py"]},
    "2": {"state": "skipped", "reason": "repository already runs gitleaks and has no agents yet"}
  },
  "policies": {"P-09": "adopted", "P-19": "adjusted: maxAgents 2"}
}
```

When you run again, read this file and continue from the first step not marked `done` or `skipped`.

Record the spec version you adopted as `"specVersion": "0.2"`. When a newer version exists, do the following:

1. Read [`CHANGELOG.md`](CHANGELOG.md) from your version onward.
2. Propose only the changes that affect steps you adopted.
3. Apply them with the same procedure as a new step.
4. Update `specVersion`.

## Step 0 · Assess

Read only. Write `.grow/assessment.md` and show it to the user. Cover:

- **Agents:** which instruction files exist (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursor/`, `.github/copilot-instructions.md`, others), and how they differ.
- **Stack:** languages, package managers, the test command, the build command, and how long a full check takes (ask, or measure one run).
- **Hooks and CI:** the hook manager in use, if any; the CI provider, and its typical duration and failure rate if visible.
- **Work and merging:** where work is tracked, how branches land, and whether a merge queue is used.
- **Machines:** how many work on this repository, with RAM, free disk and cores for this one. Which capabilities matter (simulator, GPU, …).
- **People and agents:** how many agents run at once today, and how many people.
- **Pain:** what the user says hurts most.

Then **choose a profile** from [10 · Resources](spec/10-resources.md#settings-and-profiles):

| Profile | When |
|---|---|
| `constrained` | Under 24 GiB RAM, or a laptop |
| `workstation` | 24–96 GiB RAM |
| `ci-rich` | More than that, or dedicated CI machines |

**Recommend** the steps to take now and the steps to skip, each with a reason grounded in the assessment.

## Steps

| Step | Spec | Skip when |
|---|---|---|
| 1 · One instruction file | [01](spec/01-instructions.md) | Never |
| 2 · Hygiene | [02](spec/02-hygiene.md) | Equivalent guards already run on every commit and push |
| 3 · Work items | [03](spec/03-work-items.md) | One agent and few tasks. If another tracker is in use, build only the next-up list and fill on top of it |
| 4 · Claims | [04](spec/04-claims.md) | Only ever one agent at a time |
| 5 · Ready | [05](spec/05-ready.md) | The full check suite runs in under ~3 minutes |
| 6 · Trees and hand-off | [06](spec/06-trees-and-handoff.md) | Only ever one agent at a time |
| 7 · Bundles and ship | [07](spec/07-bundles-and-ship.md) | Fewer than a few landings a day |
| 8 · Queue | [08](spec/08-queue.md) | Main has never broken after a green merge, and landings are rare. Choose hosted (A) or self-hosted (B) with the user |
| 9 · Machines and notices | [09](spec/09-machines-and-notices.md) | One machine |
| 10 · Resources | [10](spec/10-resources.md) | Machines have ample headroom and no heavy checks |
| 11 · Monitoring | [11](spec/11-monitoring.md) | Agents never run unattended |

Each step follows the same procedure:

1. **Read** the spec part completely.
2. **Find what already exists** that does part of it.
3. **Propose** the files, commands and settings you will add, and the existing pieces you will extend. Use the profile's defaults.
4. **Offer the relevant policy cards** for the step (below). Record the user's answer for each in the state file.
5. **Implement**, in this repository's language.
6. **Test:** write one test per scenario in the spec part, then run them.
7. **Route it:**
   - Add a line to `AGENTS.md`'s routing section that names the new commands' owning document.
   - Update the context budgets ([01](spec/01-instructions.md#context-budgets)).
8. **Record** the step in the state file, and commit.

**Cards by step:**

| Step | Cards |
|---|---|
| 1 | P-01, P-02, P-04, P-07, P-29 |
| 3 | P-25, P-28 |
| 4 | P-24 |
| 5 | P-03, P-06, P-08, P-13, P-14, P-15, P-16 |
| 6 | P-09, P-21 |
| 7 | P-10, P-11, P-12 |
| 9 | P-26 |
| 10 | P-17, P-18, P-19, P-20, P-22, P-23 |
| 11 | P-27 |

## Order matters

Steps 1–2 make every later step safer. Steps 4 and 6 need each other. Step 7 needs 5 and 6. Step 9 assumes 4. If the user wants to jump ahead, build the minimum of each missing earlier step that the later one relies on, and say which parts you built.

## Keep the loop running

After adoption, the system keeps itself current through the [loop](spec/00-overview.md#the-loop):

- **Watch for repetition:** read the **Friction** lines in hand-offs ([06](spec/06-trees-and-handoff.md#hand-off-record)). When the same friction appears twice, propose a check or script.
- **Prune checks:** every quarter, list checks and the date each last caught something ([01](spec/01-instructions.md#review-of-checks)), and propose removals.
- **Respect the tooling budget:** propose tooling only when it blocks delivery, or within the budget the user set ([P-01](policies/README.md#p-01--product-over-tooling-once-the-flow-works)).

## Undo

To undo a step:

1. Remove the files listed under its `added` in the state file.
2. Revert its routing lines and settings.
3. Mark the step `undone` with a reason.

Steps that later steps depend on can only be undone after those later steps are undone.
