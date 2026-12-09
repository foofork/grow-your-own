# Changelog

The spec follows the system it describes, which keeps improving. Each version lists what changed and which parts it affects, so adopters can upgrade only what they use (see [ADOPT.md](ADOPT.md#state-file)).

Each change is marked as one of:

- **breaking:** a format or command changed.
- **added**
- **changed:** a default or rule changed, with its reason.
- **fixed:** the spec was unclear or wrong.

## 0.2 · December 2026

- **added:** the reference kit (`kit/`), in standard-library Python with one test per spec scenario. It covers every part: setup (`bootstrap`), instructions (`check-refs`, `budgets`, `brief`, `ratchets`), hygiene (`hooks`, `guard-paths`, `guard-message`), work items (`items`, `fill`), claims, `scope` and `ready`, trees and hand-off (`launch`, `handoff`, `agents`, `cleanup`), `ship`, the queue (`queue`, `submit`, `queue-hosted`), machines and notices, resources (`admit`, `heavy-lock`, `sweep`) and monitoring (`watch`, `health`, `attention`, `history`). Also added the `solo-fleet` preset.
- **changed:** the `examples/` sketches are removed. The kit supersedes them, and each spec part's Reference section points at its module and tests.
- **changed:** the main-push check in [02](spec/02-hygiene.md) now applies only when `protectMain` is true. Without a queue, it would have locked a newly adopted repository out of its own main.
- **fixed:** clarifications found while building the kit. The kit's behaviour is the reference; nothing here changes a format except where marked.
  - [00](spec/00-overview.md): a network call past its deadline exits `75`, never `2`.
  - [01](spec/01-instructions.md): settings `vendorLinks`, `skillsDir` and `vendorSkillLinks`; routed documents come from `routedDocuments`; `check-refs` defines script commands, subcommands, dispatcher packages, bare paths and retired-name matching; a missing or invalid `budgets.json` exits `1`.
  - [02](spec/02-hygiene.md): **added** the `secret` kind; `patterns.json` merges over built-ins; **breaking:** `guardScope` is replaced by `guardExclude`; allow reasons must be dated; exact `--range` and default scopes; attribution rules, `attributionTerms` and the committer-date cutoff; installer rules for `pre-push`, `.git/hooks`, lefthook, pre-commit, missing tracked scripts (fail closed once `.grow/` exists) and finding the CLI; pre-push ranges and the docs-only checks.
  - [04](spec/04-claims.md): heartbeats carry `dirty` and `unpushed`; unknown reachability fails closed; what an aged nudge can and cannot override; takeover record and item-note rules; `orchestrator` defined; `claim --position`; `transfer` and `adopt` details; dependency resolution with `refs/queue/landed/` and the `migrationsDir` setting; busy-lock retry messages.
  - [05](spec/05-ready.md): the `scope.json` schema and glob rules, read at BASE; docs-eligibility and classification order; `--paths`; `needs` and per-unit expansion; deterministic trial-merge proof heads with `inputs`, `at` and `platform` in the receipt; a narrow runner digest; toolchain pins; check exit-code mapping; scheduling, the optional budget and presubmit rules; conflict and in-flight reporting; publish and cleanup exit codes; carry-forward depth.
  - [06](spec/06-trees-and-handoff.md): after landing, the shipper releases its claims on landed inputs and deletes their hand-off records; a squash landing counts through `refs/queue/landed/<tip>`.
  - [07](spec/07-bundles-and-ship.md): ship verifies a bundle proof by recomputing the trial merge from its `inputs`, then submits the inputs.

## 0.1 · December 2026

- **added:** the first public version. It covers the overview, parts 01–11, 30 policy cards and the examples.
