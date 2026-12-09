# 03 · Work items

## Problem

Tasks live in chat windows and memory. When a session ends, the context goes with it. Agents duplicate items, close work without evidence, and leave free agent slots idle because nobody wrote down what comes next.

## Adopt when

More than a handful of open tasks, or more than one agent. If the team already uses a tracker, keep it. This part then reduces to the [next-up list](#next-up-list) and [fill](#fill), with `items` reading from the tracker.

## Contract

### Item file

Each open item is a file `work/open/<ID>.md`. `ID` matches `^[A-Za-z0-9][A-Za-z0-9.-]*$` and is unique across the tree and every local and remote branch.

```markdown
---
id: search-timeout
title: Search times out on large libraries
kind: bug
state: open
who: agent
plan: search/robustness
needs: [decision-12]
paths: [src/search, tests/search]
opened: 2026-12-01
---
Done when: a 50k-item search returns in under 2 s on the reference host.

Context the next agent needs.

- 2026-12-03: reproduced on main; profile attached in work/evidence/search-timeout/.
```

**Front matter:**

- The format is `key: value` lines between `---` lines. Lists are written `[a, b]`.
- Unknown or duplicate keys are errors.
- Keys, in this order: `id, title, kind, state, who, plan, needs, paths, opened, closed, evidence`.
- Required keys: `id, title, kind, state, who, opened`.

| Key | Values |
|---|---|
| `kind` | `bug`, `follow-up`, `owner-question`, `check`; repositories may add kinds in config |
| `state` | open: `open`, `blocked`, `parked`; closed: `done`, `dropped` |
| `who` | `agent`, `owner`, or a host capability name (for example `mac`) |
| `plan` | `<plan>/<package>`; groups items into packages |
| `needs` | Item IDs or decision IDs that must be finished first |
| `paths` | Repository-relative paths the work concerns |

**Body:**

- The first line is `Done when: …`.
- Then context.
- Then dated notes, `- YYYY-MM-DD: …`, appended and never trimmed.

**Parked items:** a `parked` item needs a dated note with the reason and a reopen condition. Items are never parked in bulk.

### Commands

| Command | Behaviour |
|---|---|
| `items add TITLE --kind --who --done-when [--plan --needs --paths]` | Refuses if the ID exists anywhere (tree, local or remote branch) |
| `items add-batch FILE.json` | A list of `add` objects. Validates all and applies all or none |
| `items search TERMS…` | Every term must match, as a case-insensitive literal, in the title or body |
| `items note ID TEXT` | Appends `- <today>: TEXT` |
| `items close ID --evidence <sha\|note>` | Sets `state: done`, `closed`, `evidence` and moves the file to `work/closed/` |
| `items close ID --dropped --reason TEXT` | Sets `state: dropped` |
| `items reopen ID` | Moves it back and appends a note |
| `items packages` | Lists packages (below) |
| `items check` | Validates every item; exits `1` on any problem |

- **Evidence** is a commit SHA (7–40 hex characters) reachable from main, or a path to an existing landing note.
- **Before adding,** agents run `items search`. When an existing item covers the work, they add a dated note to it instead.

### Packages

- **Membership:** only `who: agent` items in an open state count. Items with the same `plan` form one package.
- **Ready count:** a package's ready items are those whose `needs` are all closed and whose state is `open`.
- **Must ship alone:** items of kinds configured as `alone` (for example database migrations) each form their own package and [ship alone](07-bundles-and-ship.md#inputs-that-ship-alone).
- **`items packages` output:** one line per package with its name, ready count, the first 3 ready IDs, and what it waits on (unfinished needs, blocked or parked items).

### Next-up list

`work/NEXT-UP.md`. Only list lines under the heading `## Order` count:

```markdown
## Order
### This week
- `search/robustness` where=either effort=high
- `import/epub`
- `rest`
```

- **Line format:** ``- `<name>` [where=<host capability>|either] [model=<name>] [effort=<level>]``.
- **Names:** a `name` is a package name or the word `rest`. `rest` expands to every package not named above it, with product packages before tooling packages.
- **Labels:** `###` headings are labels only.
- **Errors:** a malformed line, an unknown option, a duplicate name or an empty `## Order` section.
- **Unknown names** produce a warning, not an error.

### Fill

`fill` launches the next package into a free agent slot. A timer runs it (default every 10 minutes); it can also be run by hand.

1. **Off switch:** `fill --disable "<reason>"` writes `<common>/grow/fill-disabled` as `{at, by, reason}`, and the reason is required. While that file exists, `fill` exits `0` at once. `fill --enable` deletes it.
2. **One at a time:** it takes a non-blocking lock on `<common>/grow/fill.lock`. If the lock is held, it exits `0`.
3. **Admission:** it asks the host for room ([10](10-resources.md#admission)). With no room, it exits `0`.
4. **Choose:** it reads the next-up list from **main's** copy, not the working tree, and takes the first entry that passes every test:
   - allowed on this host (`where`);
   - has ready items;
   - none of its items is claimed ([04](04-claims.md)) or held by a running agent;
   - launching would not join another agent's tree.
5. **Launch:** it launches one agent for that package in a hand-off role ([06](06-trees-and-handoff.md)), then repeats from step 3, at most `maxAgents + 1` times.
6. **Exit codes:** a launch refused for capacity reasons exits `0`; any other refusal exits `1`.

Fill never joins another agent and never takes over a claim.

## Settings

| Setting | Default |
|---|---|
| `itemKinds` | `bug, follow-up, owner-question, check` |
| `aloneKinds` | `migration` |
| `fillIntervalSeconds` | 600 |
| `workDir` | `work/` |

## Scenarios

```
S-03-1  Duplicate ID on another branch
Given  remote branch feature/x contains work/open/search-timeout.md
When   items add "Search times out" resolves to id search-timeout
Then   it exits 1 naming feature/x

S-03-2  Batch is atomic
Given  a batch of 3 where item 3 has an unknown kind
When   items add-batch runs
Then   it exits 1 and no file is written

S-03-3  Close needs evidence
Given  an open item
When   items close ID --evidence deadbeef and deadbeef is not reachable from main
Then   it exits 1 and the item stays open

S-03-4  Package readiness
Given  plan p/a with items A (needs B) and C, and B is open
When   items packages runs
Then   p/a shows ready 1 (C) and waits on B

S-03-5  rest ordering
Given  NEXT-UP names p/a, then rest, and packages p/a, p/b (product), t/c (tooling) exist
When   the list is expanded
Then   the order is p/a, p/b, t/c

S-03-6  Fill disabled
Given  fill-disabled exists
When   fill runs
Then   it exits 0 and launches nothing

S-03-7  Fill skips claimed work
Given  the first entry's only ready item is claimed by another machine
When   fill runs with room for one agent
Then   it launches the second eligible entry
```

## Reference

The kit implements this part in [`items.py`](../kit/grow/items.py), [`fill.py`](../kit/grow/fill.py). Its scenarios are the tests in [`test_items.py`](../kit/tests/test_items.py).
