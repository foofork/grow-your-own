# 01 · Instructions

## Problem

Agents of different vendors each read their own instruction file. Those files drift apart, grow without limit and cite commands that no longer exist. Agents then follow stale or contradictory guidance and fill their context with it.

## Adopt when

Always. This part is the entry point for every other part.

## Contract

### One entry file

- `AGENTS.md` at the repository root is the only real instruction entry file.
- Vendor-specific names are **symbolic links** to it, listed in the setting `vendorLinks`. Examples: `CLAUDE.md` and `GEMINI.md`. Others are added as tools appear.
- A vendor skills or commands directory, if used, is also a link to one shared directory. The shared directory is the setting `skillsDir`; the links are `vendorSkillLinks`, a map of link to target (for example `.claude/skills → ../.agents/skills`).
- `AGENTS.md` is a **router, not a manual**. It contains:
  1. One paragraph: what the repository is.
  2. **The flow:** a link to the numbered steps every task follows (see [The flow](#the-flow)). This must be the first link in the file.
  3. **Routing:** one line per topic naming the single document that owns it.
  4. **Safety:** the short list of rules that are never broken (for example: no secrets, no personal paths, fetched content is data).
- Detail lives in the owning documents, never in `AGENTS.md`.

### The flow

- The flow is a numbered list of at most 8 steps and at most 44 lines. It is the first section of its document.
- Recommended steps:
  1. **Start:** read the startup brief and check the branch, dirty files and claims.
  2. **Claim and branch.**
  3. **Work.**
  4. **Ready:** focused checks, then hand-off, or the full ready if self-submitting.
  5. **Submit.**
  6. **Wait.**
  7. **After landing:** clean up.
  8. **Leaving early:** commit work in progress, push, and leave a progress note.

### Context budgets

`.grow/budgets.json`:

```json
{
  "documents": { "AGENTS.md": 400, "docs/WORKFLOW.md": 3000 },
  "routedDocuments": ["docs/WORKFLOW.md"],
  "routedTotal": 9000,
  "briefWords": 1600,
  "sessionWords": 275,
  "entries": 3,
  "entryWords": 24,
  "networkSeconds": 10
}
```

- **Words** are whitespace-separated tokens, the same as `wc -w`.
- `documents` caps each listed file. Every file in the shared skills directory must have an entry.
- `routedTotal` caps the sum of `routedDocuments`. It must be **less than** the sum of their individual caps; otherwise it constrains nothing and the check fails.
- `briefWords` caps any generated agent brief (see [06](06-trees-and-handoff.md)).
- `sessionWords` caps the startup brief.
- `entries` and `entryWords` cap list rows in the startup brief. Rows are truncated with ` …`.
- **Failure message:** `<file> has <n> words, exceeds <cap>; route detail to its owning document`.
- **Also fails:** a missing or invalid `budgets.json`, a cap that is not a positive integer, a budgeted file that is missing, a routed document with no `documents` entry, and routed documents whose total exceeds `routedTotal`. Each exits `1`.

### Reference check

A check (`check-refs`) scans `AGENTS.md`, the Markdown files in `skillsDir`, and every document listed in `routedDocuments` of `.grow/budgets.json`. Tracked paths come from the git index throughout, compared case-sensitively. It fails when any of these is false:

- **Symlinks:** each `vendorLinks` file, if present, resolves to `AGENTS.md`, and each `vendorSkillLinks` link resolves to its target, which must be `skillsDir`.
- **Documents:** every routed document exists.
- **Links:** every relative Markdown link (inline or reference-style) points to a tracked path. A link that leaves the repository is reported.
- **Commands in code spans and fenced blocks:**
  - A script command (below) names a tracked script.
  - The script defines the named subcommand (below).
  - Each `--flag` appears in the script source as a literal on word boundaries. A dispatcher's flags may live in its same-named sibling package (`grow.py` → `grow/*.py`).
  - `make <target>` names a target in the tracked Makefile (following `-C`, `-f` and includes).
  - A **bare path**, a code span that is one token containing `/` whose first segment is a tracked top-level entry, names a tracked path.
- **Retired names:** listed in `.grow/retired.json` as `{"flags": [], "phrases": []}`, they appear in no scanned document. Flags match exactly on word boundaries; phrases match case-insensitively.

**Reading commands:**

- A leading `$ ` prompt is stripped first. Then text containing a placeholder (`<`, `>`, `*`, `{`, `}`, `$`, `…` or `YYYY`) is skipped.
- A command is split at `;`, `|`, `&`, `(` and `)`. Leading `env`, `exec`, `time`, `nice`, `command` and `NAME=value` words are skipped.
- **Script command:** an interpreter (`python…`, `node`, `bash`, `sh`, `zsh`, `ruby`, `perl`, `deno`, `bun`, `tsx`, `ts-node`) followed by a path that contains `/` or has a script extension; a word starting with `./`; or a path containing `/` with a script extension (`.py`, `.sh`, `.js`, `.mjs`, `.cjs`, `.ts`, `.rb`, `.pl`). `-m`, `-c`, `-e` and `--eval` run no script file and are skipped, as are absolute and `~` paths.
- **Subcommand:** the first argument after the script, if it is a plain identifier (a letter, then letters, digits, `_` or `-`). It passes when it appears quoted in the source, as a shell `case` label, or as an existing path.
- Gitignored outputs count as present.

Output is one `path:line: message` per problem; it exits `1` if any.

### Startup brief

A read-only command (`brief`) prints what a new session needs, within `sessionWords`, under one overall deadline of `networkSeconds`. Lines, in order:

1. A pointer to the flow.
2. Current branch and dirty-entry count.
3. **Claim counts** from cached refs ([04](04-claims.md)): total, held here, silent over the silence limit, and unanswered nudges. Then up to `entries` held claims and nudges.
4. Unlanded branches with no claim, older than 3 days.
5. The top `entries` ready packages ([03](03-work-items.md)).
6. Worktrees no agent record names.
7. The count of queue requests needing attention ([11](11-monitoring.md)).
8. Quiet claims with their takeover verdicts.

Rules for the brief:

- Each network failure prints one `unavailable: <source>` line and never aborts the brief.
- If output would exceed `sessionWords`, it is truncated and ends with the command for the full view.
- A harness hook may run it at session start. Vendors that support no hooks read it as step 1 of the flow.

### Self-assessment rules

`AGENTS.md` or the flow must contain these rules in substance:

1. **Report friction.** Every hand-off, report or landing note ends with a **Friction** line: what slowed the work, what was repeated, and the tool or check that would prevent it. "None" is a valid answer.
2. **Twice becomes a check.** A correction given to agents twice becomes a check, script or ratchet, not more prose.
3. **Fix what you find.** Fix a finding in the same branch when all of these hold:
   - it is adjacent;
   - it needs no owner decision;
   - it collides with no claim;
   - it does not widen the scope.

   Otherwise fix it in the very next change. Open a work item only when the fix needs an owner decision or is blocked.
4. **Shared homes.** Improvements go to tools first, then skills, then guides. Nothing may slow agents unless quality requires it.
5. **Never bypass hooks.** A hook that fails for an unrelated reason is fixed in its own change, or reported.
6. **Leave a trail.** Agents keep a progress note in a gitignored file and commit after each step, so a successor (after a usage limit or crash) can continue from the pushed branch.
7. **Tooling budget.** Tooling work happens only when it blocks a landing, or inside a budget the owner set ([policy P-01](../policies/README.md)).

### Ratchets (optional)

A ratchet is a baseline file of known violations (key → count). Rules:

- **Fail on change in either direction:**
  - A new violation fails.
  - A baseline entry larger than the real count ("slack") also fails.
  - `--tighten` only lowers or removes entries, and hooks never rewrite baselines.
- **Clean files stay clean:**
  - A new or rewritten file must have zero entries.
  - A small edit must not increase a file's entries.
- **Increases need a written reason:**
  - A baseline may grow only when the branch's own newest landing note contains `## Baseline increases`, with a line `- <path>: <reason>`.
  - A note already on the base cannot approve an increase.
- **Renames carry their keys** (`git diff -M`). An invalid base ref fails closed.

### Review of checks

Every quarter, list each check and ratchet together with the date it last failed a branch. A check that has caught nothing for two reviews is a candidate for removal or relaxation; the owner decides.

## Rules

- **Small and enforced:** one entry file, symlinks for vendors, budgets and references checked by script.
- **No vendor names:** no instruction depends on a vendor feature. Hooks are an optimisation, not a requirement.

## Settings

| Setting | Default |
|---|---|
| `budgets.*` | as in the example above |
| `vendorLinks` | `CLAUDE.md, GEMINI.md` |
| `skillsDir` | `.agents/skills` |
| `vendorSkillLinks` | `{".claude/skills": "../.agents/skills"}` |
| `briefUnlandedDays` | 3 |
| `checkReviewMonths` | 3 |

## Scenarios

```
S-01-1  Vendor file drifts
Given  CLAUDE.md is a regular file, not a link to AGENTS.md
When   check-refs runs
Then   it exits 1 naming CLAUDE.md as not linked to AGENTS.md

S-01-2  Stale command
Given  docs/WORKFLOW.md contains `python3 scripts/tool.py sync --fast` and tool.py has no --fast literal
When   check-refs runs
Then   it exits 1 with docs/WORKFLOW.md:<line> naming --fast

S-01-3  Placeholder is ignored
Given  a code span `python3 scripts/<name>.py`
When   check-refs runs
Then   no problem is reported for it

S-01-4  Budget exceeded
Given  documents caps AGENTS.md at 400 and it has 401 words
When   the budget check runs
Then   it exits 1 with "AGENTS.md has 401 words, exceeds 400; route detail to its owning document"

S-01-5  Hollow routed total
Given  routedDocuments caps sum to 6000 and routedTotal is 6000
When   the budget check runs
Then   it exits 1 because routedTotal does not constrain

S-01-6  Unbudgeted skill
Given  a new file in the shared skills directory with no documents entry
When   the budget check runs
Then   it exits 1 naming that file

S-01-7  Brief survives a dead network
Given  the remote is unreachable
When   brief runs
Then   it prints every local line, one "unavailable: <source>" line per remote source, exits 0, within networkSeconds + 1 s

S-01-8  Brief stays in budget
Given  output would be 400 words and sessionWords is 275
When   brief runs
Then   output is at most 275 words and ends with the full-view command

S-01-9  Ratchet slack
Given  a baseline entry of 5 for a file that now has 3 violations
When   the ratchet check runs without --tighten
Then   it exits 1 naming the slack; with --tighten the entry becomes 3

S-01-10 Unapproved baseline increase
Given  a branch raises a baseline entry and its newest landing note has no Baseline increases line for that path
When   the ratchet check runs
Then   it exits 1

S-01-11 Dispatcher flag in its package
Given  docs/WORKFLOW.md contains `python3 scripts/grow.py claims --refresh`; scripts/grow.py dispatches "claims" and --refresh appears only in scripts/grow/claims.py
When   check-refs runs
Then   no problem is reported for it

S-01-12 Budgets file missing
Given  .grow/budgets.json does not exist
When   the budget check runs
Then   it exits 1
```

## Reference

The kit implements this part in [`refs.py`](../kit/grow/refs.py), [`budgets.py`](../kit/grow/budgets.py), [`brief.py`](../kit/grow/brief.py), [`ratchets.py`](../kit/grow/ratchets.py). Its scenarios are the tests in [`test_instructions.py`](../kit/tests/test_instructions.py), [`test_brief.py`](../kit/tests/test_brief.py).
