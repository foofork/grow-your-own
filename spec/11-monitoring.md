# 11 · Monitoring

## Problem

Unattended agents stop, stall or wait without anyone noticing. A watcher that fails quietly looks exactly like "nothing happening". The cost is hours of idle machines and work nobody picks up.

## Adopt when

Agents run while nobody is watching the terminal.

## Contract

### Rules for every watcher

- **Bound every remote call:** each one has a deadline and a fixed number of attempts.
- **No silent fallback:** a failed source never becomes an empty view. It becomes a visible error.
- **Action events only:** a watcher prints a baseline line, then only events someone must act on.
- **Debounce:** the same event repeats at most once every `repeatSeconds`. Debounce state lives in `<common>/grow/watch.json` (schema 1), shared by every watcher.

### Agent watch

`watch [--until-action]` polls every `watchSeconds`, with 3 attempts per source. It reports:

| Event | Includes |
|---|---|
| Agent stopped | The last lines of its report |
| Agent ready | Handed off or proved at a new tip |
| Overlap | Two live claims or branches touch the same files |
| Queued items | Items added to a running agent |
| New unanswered nudge | Someone nudged a claim this machine holds |

- `--until-action` returns on the first event.
- A paused or frozen remote agent host is a wait, not a failure: retry every 30 s, up to 60 times.
- A persistent failure prints `watch stopped: <reason>` and exits `1`.

### Health events

Computed from queue and host state:

| Event | Fires after |
|---|---|
| Queue stalled while testing or promoting | 1.5 × the longest test phase of the last 10 landings (45 min when no history) |
| Queue stalled in another state | 300 s |
| Policy install pending ([08](08-queue.md#policy-upkeep)) | 25 min |
| Queue worker not running | 300 s |
| Queue hold present | At once |
| Free agent slots idle while packages are ready | 120 s, listing the largest ready packages |

### Queue attention

`attention` lists:

- **Stopped requests:** `failed` or `conflict` requests whose inputs did not land through a later request or main, with similarly named later requests as hints.
- **Nudges** on this machine's claims, and quiet claims ([04](04-claims.md#takeover)).
- **Health lines** from the queue host.

The [startup brief](01-instructions.md#startup-brief) shows its count, and `status` shows it as a header.

### CI metrics

Each CI and ready run writes a bounded, content-free report, written atomically:

```json
{"schema": 1, "candidate": "<sha>", "phases": [{"name": "unit", "seconds": 212}], "slowest": [], "cache": {"hit": 120, "miss": 8, "bypass": 0}, "failures": [{"phase": "unit", "command": "unit:search", "exitCode": 1, "firstError": "…"}], "host": {"cpus": 16, "memGiB": 64, "load": 0.4}}
```

- **Bounds:** failure lines are at most 300 characters, and `slowest` holds the 5 slowest phases.
- **Content-free:** no source code, file contents or personal data beyond paths.
- **History:** reports are kept for the failure history.

### Failure logs

- **Where:** full logs of failed runs are private, under `<common>/grow/failures/`, never inside a checkout or the repository.
- **Retention:** kept `failureLogDays`.
- **Size:** each keeps the head and tail of the output, up to 4 M characters.
- **First errors:** detected by configurable patterns.

### Failure history

`history [--days N]` summarises CI reports by phase and first error. It answers:

- which checks fail most;
- how many server minutes failed runs cost per day;
- which failures a local fast tier would have caught.

This is how [policy decisions](../policies/README.md) get their numbers.

## Settings

| Setting | Default |
|---|---|
| `watchSeconds` | 20 |
| `repeatSeconds` | 900 |
| `failureLogDays` | 14 |

## Scenarios

```
S-11-1  Failed source is not empty
Given  the queue host is unreachable
When   watch polls 3 times
Then   it prints watch stopped: <reason> and exits 1, never an empty queue view

S-11-2  Debounce
Given  the queue has been stalled for 20 min
When   watch runs twice 5 min apart
Then   the stall event is printed once

S-11-3  Idle slots
Given  1 free agent slot and a ready package for 3 min
When   health runs
Then   it reports idle slots with the package name

S-11-4  Stop after absorbed inputs
Given  request R failed, and a later request landed R's inputs
When   attention runs
Then   R is not listed

S-11-5  Logs stay private
Given  a failed ready run
When   its log is stored
Then   it is under <common>/grow/failures and git status in every tree is unchanged
```

## Reference

The kit implements this part in [`monitor.py`](../kit/grow/monitor.py). Its scenarios are the tests in [`test_monitor.py`](../kit/tests/test_monitor.py).
