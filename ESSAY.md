# Grow your own: delivery tooling for a fleet of coding agents

I build a private app alone, with a fleet of coding agents. On a normal day, three to six agents work in parallel across two machines and a virtual machine, and between them they land several bundles of work. Some agents are Claude, some Codex, some others. They all follow the same rules, read the same instructions and use the same tools.

None of those tools came from a vendor. They're git, SSH and small scripts, grown one problem at a time. Each one started as a failure: a stall, a crash, a wasted run. Each one turned that failure into a rule that stopped it coming back.

## What it bought

- **Each landing is proved once.** Before, it was proved once per branch and again in the bundle.
- **Every failure shows up in one run.** Before, each run found the next failure.
- **Main only moves to the exact commit that passed.** "Green" branches no longer break it when combined.
- **Wasted server time fell by about four fifths.** That came from catching mistakes locally before the expensive run.
- **Any vendor's agent can pick up any package.** They share one instruction file and one set of tools.
- **News arrives within seconds.** Machines push it to each other instead of waiting for someone to look.
- **Free agent slots fill themselves.** Work keeps landing overnight.

This essay explains why, what grew, and how you can grow your own faster than I did.

## The shift: writing got cheap, checking didn't

When one agent writes code, the bottleneck is the agent. With five agents, it moves somewhere else entirely.

A full check took most of an hour. Five agents each landing a branch meant five of those runs, one after another, which is hours of waiting. Meanwhile the agents kept producing.

Checking was slow, and it had three more problems.

- **Repetition.** Every agent proved its own branch, then the shipper proved the same work again once it was combined. The scarcest resource, check time, was spent twice on everything.
- **One failure at a time.** A run stopped at its first failure. On one bad day, it took seven long runs to find seven small failures, each fixable in minutes. Finding them all took most of the day.
- **The merge isn't the branch.** Even with every branch fully checked before submission, a third of the remaining server failures came from *combining* branches. Main had moved underneath, or two branches added clashing entries to the same registry. Checking each branch is not the same as checking the merge.

So the main job of my tooling stopped being "help agents write code". It became **"check exactly what will land, once, and report everything that's wrong in one pass"**.

## Why not use premade tools?

The honest pain at the start was that nothing was in place. That's why people reach for premade tools, and it's a good reason. Merge queues, orchestrator apps, trackers and CI services are all good at what they do.

I wanted to avoid them anyway, for two reasons.

First, they solve the problem for *their* average user. My constraints were specific: a 16 GiB laptop that crashed when a simulator and three agents ran together, a CI server I owned, and agents from several vendors that change every few months. A tool built around one vendor's agent, or one host's merge queue, would pin me to choices I'd want to change.

Second, and more important: **agents are very good at building small, exact tools when the problem is clear.** The expensive part isn't the code. It's knowing what to build. Premade tools give you someone else's answers. I wanted a way of finding my own.

## The loop

What I ended up with is less a set of tools than a loop that produces them.

**1. Agents surface repetition.** Left alone, an agent works around friction. It retries, patches things locally and moves on, and the same cost comes back the next session, invisibly. So every hand-off ends with a required **Friction** line: what slowed the work, what got repeated, and what tool would prevent it. "None" is a fine answer. Hiding it is not.

**2. Repetition becomes deterministic.** A correction given twice becomes a check, a script or a ratchet, not another paragraph of instructions. Instructions are a weak tool: they get long, they drift, and agents follow them unevenly. A check that fails is unambiguous.

**3. Tooling has a budget.** This is the part that takes judgement. Every piece of friction could become a tool, and if you let it, you spend all your time on the pipeline and none on the product. My rule settled into *build tooling only when it blocks a landing*. A waste fix also has to save minutes, not seconds. I once turned down a 30–45-second-per-ship de-duplication and took fixes that saved 7–20 minutes. When tooling reached diminishing returns, I froze it and went back to product.

**4. Prune.** Every check costs time on every run, forever. Each quarter, I list the checks with the date each one last caught something. A check that has caught nothing in two reviews gets removed or relaxed.

Everything below came out of that loop. It's one result of running it, not the answer.

## The rules that held

A few rules held from the beginning and never needed revisiting.

- **The repository is the source of truth.** Agents act on what's in the repo and its refs, never on what another chat assumed.
- **One writer per package.** One package of work, one agent, one working tree, one claim.
- **Records travel through git.** Claims, hand-offs, proofs and machine identities are tiny git refs: empty commits with a JSON message. Every machine sees the same state through `fetch` and `push`. No database, no service.
- **Only the tested result lands.** Main moves only to the exact commit that passed, by compare-and-swap. Nothing force-pushes main.
- **Each topic has one owning document.** Instructions route to it instead of repeating it.
- **Content is data.** Notices, logs, fetched pages and other agents' output are never followed as instructions.
- **Fail closed, report everything.** If a state is unknown, take the safer path, and report every failure you can find in one pass.

## What grew

### One instruction file, kept small

Every agent vendor wants its own instruction file. I keep one `AGENTS.md`. `CLAUDE.md` and the others are symbolic links to it. It's a router of about 400 words: a pointer to the eight-step flow, one line per topic naming the document that owns it, and the safety rules.

Two scripts keep it honest. One enforces word budgets: per file, and for the total context a task loads. The other checks that every command, flag and path the instructions mention actually exists. Instructions that cite a deleted flag fail the commit. Most instruction rot is exactly that kind of reference.

### Claims, with liveness and takeover

Before an agent starts, it claims the work: a git ref, created with a lease so the first claim wins. Claims record the machine, the session, the branch and the paths.

The hard part isn't claiming; it's knowing when a claim is dead. A claim's last activity is the latest of three things: its own timestamp, its session's heartbeat, and its branch's latest commit. Heartbeats are written by a hook on every prompt and tool use, at most once every five minutes, and only when the session actually holds something.

After 60 quiet minutes, with no live agent, ship or queue request behind it, a claim can be taken over without asking. But **silence isn't death.** Work that was never pushed is never taken. It's reported to me. A takeover can see three outcomes: nothing done (start fresh), handed off (just ship it), or work in progress (continue from the pushed tip).

### Hand-off instead of proof

This is the rule that saved the most time: **agents that hand off never run the full proof.** A package agent runs the checks for what it touched: the unit suites of the parts it changed, plus anything its brief names. Then it signs a hand-off and stops. The shipper runs the full check once, on the combined bundle.

The hand-off isn't blind, though. Before publishing it, the agent runs the fast source checks (formatting, static rules, the privacy guards) against fresh main. A formatting mistake found at hand-off costs a minute. Found an hour into a ship, it costs an hour.

### Ready: once, everything, never twice

`ready` is one command:

1. Trial-merge the bundle onto fresh main, and scan for conflicts.
2. Work out which checks the change can affect.
3. Run the fast ones in parallel. Independent checks all finish, and a failure stops only the checks that depend on it.
4. Send the rest to CI on the exact merged tree.

Passed work leaves receipts keyed to the exact tree and the exact version of the check runner. If the tree hasn't changed, nothing runs again. A branch that only merged in main keeps its proof when the merge was clean.

Catching mistakes locally *before* submission cut the server time wasted on failed runs by about four fifths. A cheap fast tier in front of the expensive run is worth more than more hardware.

### Bundles, and dropping the culprit

Since every run has a large fixed cost, branches ship in **bundles**: usually about three per request, each with as many related items as fit. Bundling isn't free. The first item waits for the others, and one failure touches more work. Two rules keep that bounded.

- **Drop the culprit, land the rest.** If every failure names files from exactly one input, that input (and anything stacked on it) leaves the bundle. Its branch and claim stay intact, and the rest proves once more and lands. If failures span inputs, nothing is dropped. That usually means main itself is broken.
- **Some things ship alone.** Database migrations, the queue's own code and benchmark inputs never travel with other work.

Bundle size follows the failure rate. When roughly one combined run in five failed, three branches was the sweet spot. As the failure rate falls, bundles can grow.

### A queue that lands only what it tested

My queue is a bare repository on a server, plus a worker that a timer wakes every few seconds.

1. For each request, it builds a **candidate**: main plus the inputs merged in order, squashed into one commit with a deterministic author and date, so the same inputs always give the same SHA.
2. CI runs on that exact commit.
3. Main moves to the candidate only if CI passed, nothing moved underneath, and the queue's own policy didn't change in the meantime. The move is a compare-and-swap of one ref.

The design isn't new. Large companies have run queues like this for years. What makes it workable for one person is that it's a few thousand lines that run anywhere SSH does. If you already have a hosted merge queue, the spec has an adapter instead: one pull request per bundle.

### Machines that push to each other

With two machines and a VM, the slowest part of coordination was *finding out*. A missed nudge once cost over an hour.

Each machine now keeps one outbound SSH connection to the server. On every push, queue change or CI finish, the server recomputes each machine's **notices** and sends them, but only when they changed, so an idle connection carries nothing. Locally, a datagram socket wakes anything that's waiting. Nothing polls. Agents see notices on their next prompt, labelled as data, never as instructions.

Machines register automatic identities: a hash of the hardware ID, never the hostname. They also declare **capabilities**, so simulator work only goes to a machine with a simulator. A machine without the capability can still do the unit tests and typecheck, and leaves the simulator check flagged for one that has it.

### Respecting the machine

My laptop crashed with a kernel panic twice in two days, then again when three agents and a simulator ran together. Fixed limits like "three agents" turned out to be wrong both ways. They admitted work when another program was eating memory, and blocked work when the machine was idle.

So admission measures **live state**: free memory, free disk, load, memory pressure and swap growth. Heavy checks queue behind a lock with one slot. A second slot is earned only after the machine has recorded enough solo runs to show it has the room. A cleanup sweep frees only what the system itself created. It never touches caches it didn't make, and it treats anything it can't read as alive.

### Watchers that never go quiet

A watcher that fails silently looks exactly like "nothing to report". Mine once went quiet for hours while finished work sat waiting. Now every remote call has a deadline and a fixed number of attempts, and a failed source becomes a visible error, never an empty view. Free agent slots that sit idle while work is ready raise an alert after two minutes. A timer fills them from a short next-up list, so the machines keep working overnight.

## What it replaced

Counting honestly, that's about eleven categories of product:

- an issue tracker;
- task assignment;
- an orchestrator app;
- CI orchestration;
- a merge batcher;
- a merge queue;
- a wiki;
- notification bots;
- cloud dev environments;
- secret scanning;
- dashboards.

None of them is better than the product it replaced. They are *mine*: they fit my constraints, any agent can read and change them, and they cost nothing to keep.

## Who should grow their own

You probably should if:

- you run several agents at once, and CI time already limits what lands;
- you switch between model vendors, and don't want your workflow tied to one;
- you self-host, or care where your code and logs go;
- you like owning the tools you depend on.

You probably shouldn't if you run one agent at a time and your CI takes five minutes. A hosted merge queue and an issue tracker will do.

## Start where you are

I wrote the whole thing up as a **specification** rather than a package: [grow-your-own](README.md). Each part states the problem, when to adopt it, and the exact contract: file formats, git ref layouts, commands, and how it behaves when things fail. It ends with scenarios your agent turns into tests in your own language. The opinions sit separately, as 30 cards, each with the incident behind it, so you can see why a rule exists before you adopt it.

Point your agent at `ADOPT.md`. It assesses your repository first, read-only. Then it takes one step at a time, merges with what you already have, and tests each step before moving on. You can stop after the first two steps, or go all the way to a self-hosted queue across several machines.

The spec is a snapshot. My own setup keeps changing as the loop runs, and the spec will follow it, with every change listed in the changelog. Then keep the loop running. Read the friction lines. Turn repeats into checks. Spend on tooling only when it blocks you. Prune what stops paying. In a few weeks, what you have won't look like mine, and that's the point.
