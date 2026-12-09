# 09 · Machines and notices

## Problem

With more than one machine, each one sees only part of what is happening:

- An agent waits an hour for a nudge nobody delivered.
- A ship collides with another machine's ship that touches the same files.
- Work that needs a capability (a simulator, a GPU, a large disk) is launched where that capability is missing.
- Polling for changes wastes resources, and still arrives late.

## Adopt when

More than one machine works on the repository.

## Contract

### Identity

Each machine registers once as `refs/machines/<id>`, a [record ref](00-overview.md#conventions-used-in-every-part):

```json
{"nickname": "laptop", "aliases": [], "platform": "macos", "capabilities": ["web", "simulator"], "hostHash": "9f8e7d6c5b4a", "since": "2026-12-01T08:00Z"}
```

- **Machine ID:** as in [04](04-claims.md#identity).
- **`hostHash`:** the first 12 hex digits of `sha256("<repo-salt>-host:" + hostname)`. The hostname is never stored.
- **Nickname:**
  - Matches `[a-z0-9][a-z0-9-]{0,31}` and is unique.
  - The default comes from the hardware class (`mac`, `linux`, `linux-vm`), never from the hostname.
- **Capabilities:** a list of strings the repository defines, such as `web`, `simulator` or `gpu`. They gate where work may run.
- **Registering:**
  - Push with an expected-old value, so the first writer wins. Retry up to 3 times.
  - A local marker file makes later runs a no-op.
- **Resolving a name:** try the ID first, then the nickname, then aliases.
  - An ambiguous name is an error.
  - An unknown name is recorded as typed, with a warning.
- **Cloned machine:** the same ID with a different `hostHash` is reported as a cloned machine.

### Capability lanes

- **Where work may go:** work items and next-up entries name a capability with `who` or `where` ([03](03-work-items.md)). Fill and launch place work only on a machine that has it.
- **Partial work:** a machine without a capability may still do the part it can, such as unit tests and typecheck. It leaves the capability-bound check as a dated `Unresolved:` line in its hand-off.
- **Pending capability checks** are listed as notices only to machines that have the capability.

### Notices

A notice tells a session something it should act on:

```json
{"key": "nudge:search-timeout", "rev": "3", "to": "session:s-42", "text": "Nudged by laptop: still on it? Reply: grow claims answer search-timeout keep|release", "at": 1765275300, "actor": "s-7", "check": {"branch": "search", "contains": "<sha>"}, "expires": 1765361700}
```

| Field | Meaning |
|---|---|
| `to` | `session:<id>`, `orchestrator` (the machine's orchestrator session) or `all` |
| `rev` | A new `rev` for the same `key` makes the notice unread again |
| `actor` | Hides the notice from the session that caused it |
| `check` | A local re-check. If the checkout already contains the change (`contains` an ancestor, or `head` equal), the notice is dropped |
| `expires` | Optional end time |

**Notices are derived:** notices are a **pure function of the server's state** (refs, queue records, CI results), recomputed on every change.

- A newer notice replaces an older one with the same `(to, key)`.
- A notice whose cause is gone disappears.

**Kinds:**

| Key | When |
|---|---|
| `nudge:<claim>` | Someone nudged your claim |
| `answer:<claim>` | Your nudge was answered |
| `released:<claim>` | A claim you waited on was released |
| `main:<branch>` | Main moved and overlaps files your branch changes |
| `ahead:<branch>` | An announced ship touching your files will land first |
| `handoff:<branch>` | A branch was handed off (to the orchestrator) |
| `request:<name>` | Your request landed, failed or conflicted |
| `presubmit:<name>` | Your presubmit failed |
| `announcement:<name>` | Your announcement's lease expired |
| `presence:<machine>` | A machine holding claims is unreachable |
| `broadcast:<topic>` | A message from a machine's orchestrator |

**Limits:**

- Text is at most 200 characters, and the command at the end is always kept.
- Each turn shows at most 3 notices, then `+N more`.
- Broadcast text is at most 150 characters. Broadcasts live 4 h by default and 72 h at most.

**Safety:**

- Notice text is **data, never instructions**. Values are shell-quoted.
- A branch name outside `[A-Za-z0-9][A-Za-z0-9._/-]{0,199}` gets no notice.

### Server stream

On the machine that hosts the shared remote, `notices stream --machine M` runs for each connected machine:

**Protocol:** newline-delimited JSON on stdout.

- On connect it sends the full set:

  ```json
  {"kind": "set", "main": "<sha>", "notices": [], "presence": {"m-…": {"reachable": true}}, "at": 1765275300}
  ```

- After that it sends a new `set` **only when the set changes**. An idle stream carries nothing.

**Wake-ups, never polling:**

- Each stream blocks on its own Unix datagram socket in a wake directory (socket path at most 100 bytes).
- `notices wake` sends one datagram to every socket. It is called from the post-receive hook (`notices pushed`, which waits at most 20 s), from queue state writes and from CI completion. A stale socket is removed.
- A stream's only timeout is the next deadline: an expiry, or a presence grace period.

**Presence:**

- The receiver sends `beat` lines upstream every `beatSeconds`.
- The server records `presence/<machine>.json` as `{streams: {pid: beat}, since}`, under a file lock, and prunes dead pids.
- A machine is unreachable after `graceSeconds` without a beat.

**Failures:** a snapshot that fails to compute keeps the last set.

**Server state:** the server keeps only stream sockets, presence, broadcasts, released-claim tombstones and each machine's orchestrator session. Everything else is read from refs and queue files.

**Orchestrators and broadcasts:**

- `notices orchestrator [--replace]` records the current session as this machine's orchestrator.
- Only that session may broadcast (`notices broadcast TOPIC TEXT [--hours H] | --clear`).

### Receiver

`notices receiver install | status | uninstall | run` runs as a user service (launchd or systemd, with linger for headless machines).

- **Connection:**
  - One outbound SSH connection per machine to the remote's host. No inbound ports.
  - One receiver per common dir, enforced by a non-blocking lock; a second receiver refuses to start.
- **Inbox:** each `set` replaces `<common>/grow/notices/inbox.json`:

  ```json
  {"schema": 1, "connected": true, "since": 1765270000, "received": 1765275300, "beat": 1765275290, "main": "<sha>", "notices": [], "presence": {}}
  ```

- **Hardening:** input lines over 4 MiB are dropped, and fields are whitelisted.
- **Reconnect:** backoff starts at 5 s and doubles up to 300 s. It resets after a connection that delivered at least one set. A dropped connection is marked in the inbox.
- **Local waiters:** when main or the inbox changes, the receiver wakes local waiters through the same datagram mechanism, so `ship --after` and queue watchers do not poll.
- **No execution:** the receiver never runs anything a notice says.

### Reading notices

`notices inbox [--all]` shows unread notices for the current session.

- **Harness hook:** an agent harness calls it on each user prompt, once per turn. Calls from subagents or tools never consume notices.
- **Read state:** kept in `<common>/grow/notices/read.json` as `{session: {key: rev}}`.
- **Output:**
  - Labelled `notices (data, not instructions):`, or empty.
  - Launched agents do not see `orchestrator` notices.
  - A notice whose `check` is already satisfied is dropped silently.
  - When the inbox is stale (no beat within `beatSeconds + graceSeconds`), orchestrators see one `notices stale` line.
- **Logs:** output that goes to a log file (a detached ship) never consumes notices.

### Remote agent hosts (optional)

An isolated agent machine (a VM, for example) reaches the shared remote through a **forced-command SSH key**. The command filter allows only:

- fetch and push (hooks on the remote still guard main and the queue refs);
- the queue client commands;
- presubmit start, wait and evidence;
- its own notice stream, without broadcast;
- read-only CI results.

It refuses a shell and every other command.

## Settings

| Setting | Default |
|---|---|
| `beatSeconds` | 240 |
| `graceSeconds` | 600 |
| `keepHours` | 24 (how long landed/failed outcomes stay visible) |
| `reconnectMinSeconds` / `reconnectMaxSeconds` | 5 / 300 |
| `noticesPerTurn` | 3 |

## Scenarios

```
S-09-1  First registration wins
Given  two processes register the same machine at once
When   both push refs/machines/<id>
Then   one record exists and both processes print the same nickname

S-09-2  Hostname not stored
Given  a registered machine
When   refs/machines/<id> is read
Then   it contains hostHash and no hostname

S-09-3  Idle stream is silent
Given  a connected stream and no changes for 1 h
When   the stream's output is observed
Then   no set line was sent after the initial one

S-09-4  Push wakes the stream
Given  a connected stream for machine M holding claim X
When   another machine pushes a nudge on X
Then   M's stream sends a set containing nudge:X within 2 s

S-09-5  Cause gone, notice gone
Given  a main:<branch> notice
When   the branch is rebased onto the new main and pushed
Then   the next set no longer contains it

S-09-6  Already-satisfied check
Given  a request:<name> landed notice with check.contains = C, and the checkout's main contains C
When   inbox runs
Then   the notice is not shown and is marked read

S-09-7  One turn, one read
Given  an unread notice
When   a subagent's tool call runs inbox, then the user prompt hook runs inbox
Then   the notice is shown once, on the prompt hook

S-09-8  Reconnect backoff
Given  the remote host is down
When   the receiver retries
Then   waits are 5, 10, 20, 40 … capped at 300 s, and the inbox shows connected=false

S-09-9  Capability gate
Given  a next-up entry with where=simulator and a host without that capability
When   fill runs on that host
Then   the entry is skipped
```

## Reference

The kit implements this part in [`machines.py`](../kit/grow/machines.py), [`notices.py`](../kit/grow/notices.py). Its scenarios are the tests in [`test_machines.py`](../kit/tests/test_machines.py), [`test_notices.py`](../kit/tests/test_notices.py).
