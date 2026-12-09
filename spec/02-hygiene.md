# 02 · Hygiene

## Problem

Agents copy whatever they see into code, docs, fixtures and commit messages. That includes home paths, private addresses, people's names, remote URLs and vendor attribution lines. Pushed history is hard to clean, so these must be stopped before a commit or push.

## Adopt when

Always, before the first agent commits.

## Contract

### Hook installer

The `hooks install` command:

- **Installs** `pre-commit`, `commit-msg`, `pre-push` and (optionally) `post-commit` as thin wrappers. Each wrapper resolves the repository top level and runs the tracked hook script `.grow/hooks/<hook>`.
- **Tracked scripts:** it writes each `.grow/hooks/<hook>` that is absent, even when it only prints lines for a manager. It never overwrites one.
- **Missing tracked script:** a wrapper whose tracked script is missing fails closed (exit `1`) when the checkout has `.grow/`. It warns and passes only when there is no `.grow/`, because that checkout predates adoption.
- **Finding the CLI:** the tracked scripts run the CLI named by `GROW_CLI`, else the setting `cli`, else the path recorded at install.
- **Chains with existing hook managers.** It detects husky, pre-commit, lefthook, a custom `core.hooksPath`, or non-sample hooks already in `.git/hooks`.
  - **Something already present:** it adds a call to the tracked script from the existing manager's hook and leaves the manager in charge. If it cannot do that safely, it prints the one line the user should add, changes nothing, and exits `1`.
  - **Safe to append:** a shell script with no `exit` or `exec` line. A missing hook is created.
  - **`pre-push`:** its stdin cannot be shared between two consumers, so it chains only when the manager has no `pre-push` with commands; otherwise it prints the line.
  - **Existing `.git/hooks`** with no `core.hooksPath`: it chains there and does not set `core.hooksPath`.
  - **lefthook and pre-commit:** it prints a YAML snippet for their config file.
  - **Nothing present:** it sets `core.hooksPath` to its own wrapper directory. It sets `core.hooksPath` only when unset.
- **Is idempotent:** running it twice changes nothing.
- **Off switch:** `GROW_HOOKS=0` makes every wrapper a no-op, for emergencies. Agents must never set it (see [01](01-instructions.md#self-assessment-rules), rule 5).
- **Repeated rewrites (optional):** if a repository has files that two machines append dated lines to (for example a status log), it may register a merge driver that unions dated `- YYYY-MM-DD` lines. Without the script, the driver falls back to `git merge-file`.

### Hook duties

| Hook | Runs |
|---|---|
| `pre-commit` | Format fixes on staged files, then the path guard on staged files, then the repository's own fast staged checks |
| `commit-msg` | The message guard |
| `pre-push` | Per pushed ref (below) |
| `post-commit` | Optional: mark the agent's tip as due for a background push. No network in the hook |

`pre-push` reads `<local ref> <local sha> <remote ref> <remote sha>` lines on stdin and decides per ref:

- **Record refs** (`refs/claims/*`, `refs/machines/*`, `refs/proofs/*`, `refs/handoffs/*`): when the commit has an empty tree and a parent already on the remote main, only the commit message is scanned for secrets. Main's history is never rescanned per record. Rescanning it made batches of claim pushes time out.
- **Main**, when `protectMain` is true: refuse unless a passed proof receipt ([05](05-ready.md)), local or under `refs/proofs/*`, names the pushed commit's exact tree. Runner and toolchain validity are ready's job, not the hook's. Set it once a queue owns main ([08](08-queue.md)). Before that, main is pushed like any branch, so adopting the kit never locks a repository out of its own main.
- **Pushed range:** from the remote's old SHA when it is known locally. When it is not (a new branch, or a stale tracking ref), from the remote main's tracking ref; with neither, the commit's full history.
- **Docs-only changes** ([05](05-ready.md#scope)): the path guard and message guard on the range, plus `check-refs` and the budget check ([01](01-instructions.md)).
- **Other branches:** the path guard and message guard on the range, plus the repository's focused fast checks.

### Path guard

`guard-paths [--staged | --range REV | --root DIR]`. It scans files in its scope against these built-in kinds:

```json
{
  "home-path":       "/(home|Users)/[^/\\s]+/",
  "private-address": "\\b(10\\.\\d+|192\\.168|172\\.(1[6-9]|2\\d|3[01])|100\\.(6[4-9]|[7-9]\\d|1[01]\\d|12[0-7]))\\.\\d+\\.\\d+\\b",
  "secret":          "<private-key headers and common token formats>"
}
```

- **`secret`** matches `-----BEGIN … PRIVATE KEY-----` headers and well-known access-token shapes (cloud access key IDs, code-host tokens, chat-app tokens, `sk-` API keys).
- **`.grow/patterns.json`** (kind → regex) merges over the built-ins. A `null` value disables a built-in kind. Invalid JSON or a bad regex exits `2`.

**Denylist:**

- A gitignored file `.grow/private/denylist` holds one case-insensitive literal per line: names, usernames, hostnames, company names.
- Its path can be overridden with `GROW_DENYLIST`. The file is never committed.
- A match reports kind `denylisted` and never prints the matched term.

**Allowlist:** `.grow/allow.json` is a list of `{"path", "kind", "contains"?, "reason"}`. An entry matches when path and kind are equal and, if `contains` is set, the line contains it.

- **Dated reasons, enforced:** every reason must contain a `YYYY-MM-DD` date. An entry without path, kind or a dated reason is ignored and reported as `.grow/allow.json:1: entry <n> needs path, kind and a reason with a date`.
- **The allowlist itself** is scanned like any file. If a `contains` value matches a kind, add an entry for `.grow/allow.json` with that kind and no `contains`.

**Scope:**

- **Default and `--root DIR`:** all tracked files (under `DIR`), read from the working tree. Files missing from a sparse checkout are read from the git blob.
- **`--staged`:** the staged content of added and changed files.
- **`--range REV`:** every blob added or changed by any commit in the range, intermediate and merge commits included. A single SHA means all of its history.
- **Skips** binaries (a NUL byte in the first 8 KiB), lock files, build output, and paths matching `guardExclude` globs. Tests and Markdown are included.

**Output:** `path:line: <kind> (make it a setting, or add a reviewed allow entry)`, then exit `1`.

**Caching:** results are cached per blob SHA, keyed by the patterns, the denylist digest and the guard version. The allowlist is applied after the cache.

### Message guard

`guard-message <file> | --range REV`. It ignores comment lines (`core.commentChar`) and everything below a scissors line, and rejects:

- **Every path-guard kind**, including denylisted terms.
- **`remote-url`:** `ssh://`, `git://`, `file://` URLs, URLs ending `.git`, `user@host:path`, `host:/path`, and `Merge … of <url>`.
- **`attribution`:** trailers or lines crediting a tool or vendor, when the repository's attribution policy is `none`.
  - The setting `attributionPolicy` is `none` or `allow`.
  - **Always:** `Generated-by:`, `Assisted-by:`, `AI-assisted:` and `AI-generated:` trailers.
  - **Only when the line names a listed tool:** `Co-authored-by:`, `Created-by:`, `Written-by:` and `Authored-by:` trailers, and lines such as "generated with" or "built using". The built-in list covers common coding tools and vendors and `[bot]` accounts; `attributionTerms` extends it.
  - **Cutoff:** with `--range`, commits whose committer date is before `attributionCutoff` (an ISO date) are exempt, because pushed history cannot be rewritten. A message file (as `commit-msg` gets it) is never exempt.

**Output:** `commit message: <kind>` for a message file, or `<sha12>: <kind>` per commit in a range. It prints the kinds only, never the matched values, and exits `1` on any.

### Identity comes from settings

The owner's name, email, hosts and paths come from local settings or environment, never from tracked source. The guards enforce the paths and denylist; review enforces the rest.

## Settings

| Setting | Default |
|---|---|
| `attributionPolicy` | `allow` |
| `protectMain` | `false` |
| `attributionCutoff` | none |
| `attributionTerms` | none (extra tool names for the attribution check) |
| `guardExclude` | none (globs the path guard skips) |
| `cli` | the path recorded at install |
| `GROW_CLI` | unset (overrides `cli`) |
| `GROW_DENYLIST` | `.grow/private/denylist` |

## Scenarios

```
S-02-1  Existing hook manager kept
Given  core.hooksPath points at a husky directory
When   hooks install runs
Then   core.hooksPath is unchanged and husky's pre-commit calls .grow/hooks/pre-commit (or the exact line to add is printed and nothing changes)

S-02-2  Idempotent install
Given  hooks install has run
When   it runs again
Then   no file or config changes

S-02-3  Home path in code
Given  a staged file contains /Users/alex/project
When   pre-commit runs
Then   the commit is refused with <file>:<line>: home-path

S-02-4  Denylist hit is not echoed
Given  the denylist contains "acme-internal" and a staged doc mentions it
When   guard-paths runs
Then   it reports kind denylisted at file:line and the output does not contain "acme-internal"

S-02-5  Reviewed exception
Given  an allow entry {path: "docs/net.md", kind: "private-address", reason: "2026-01-02 example range"}
When   guard-paths scans docs/net.md
Then   that match is not reported

S-02-6  Attribution blocked
Given  attributionPolicy is none and a message has a vendor Co-authored-by trailer
When   commit-msg runs
Then   the commit is refused with kind attribution only

S-02-7  Record ref push is cheap
Given  a claim ref whose commit has an empty tree and a parent on remote main
When   pre-push runs
Then   only that commit message is scanned

S-02-8  Missing tracked hook fails closed
Given  a checkout with .grow/ whose .grow/hooks/pre-commit was deleted, and the wrapper is installed
When   a commit runs
Then   the wrapper exits 1 naming the missing script; without .grow/ it would pass

S-02-9  Existing pre-push is not chained
Given  core.hooksPath points at a directory whose pre-push already runs a command
When   hooks install runs
Then   that pre-push is unchanged, the line to add is printed, and install exits 1

S-02-10 Undated allow reason ignored
Given  an allow entry {path: "docs/net.md", kind: "private-address", reason: "example range"}
When   guard-paths scans docs/net.md
Then   the match is reported, along with the entry needing a dated reason
```

## Reference

The kit implements this part in [`guards.py`](../kit/grow/guards.py), [`hooks.py`](../kit/grow/hooks.py). Its scenarios are the tests in [`test_hygiene.py`](../kit/tests/test_hygiene.py).
