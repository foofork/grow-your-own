"""Work items, packages and the next-up list (spec/03-work-items.md).

Usage: grow items <command> ...

  add TITLE --kind K --who W --done-when TEXT [--id ID] [--plan P] [--needs ...] [--paths ...]
  new ...                        same as add
  add-batch FILE.json            a list of add objects; all or none
  search TERMS...                every term, case-insensitive, in title or body
  list [--all] [--state S] [--plan P] [--who W]
  show ID
  note ID TEXT
  close ID --evidence SHA|NOTE   or: close ID --dropped --reason TEXT
  reopen ID [--reason TEXT]
  packages                       one line per package: ready count, first ready IDs, waits
  ready [--main]                 the next-up list expanded and ranked, with eligibility
  check                          validate every item; exit 1 listing every problem

Items are files <workDir>/open/<ID>.md and <workDir>/closed/<ID>.md. Commands edit the working
tree and never commit. Injection point: today() -> "YYYY-MM-DD" (patch it in tests).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass, field

from . import common
from .common import EXIT_OK, EXIT_VERDICT, GrowError, git, rev

KEYS = ["id", "title", "kind", "state", "who", "plan", "needs", "paths", "opened", "closed", "evidence"]
REQUIRED = ["id", "title", "kind", "state", "who", "opened"]
LIST_KEYS = {"needs", "paths"}
OPEN_STATES = ("open", "blocked", "parked")
CLOSED_STATES = ("done", "dropped")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NOTE_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2}): (.*)$")
WHO_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PLAN_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
ENTRY_RE = re.compile(r"^- `([^`\s]+)`((?:\s+\S+)*)\s*$")
ENTRY_OPTIONS = ("where", "model", "effort")

SETTINGS = {"itemKinds": ["bug", "follow-up", "owner-question", "check"], "aloneKinds": ["migration"],
            "fillIntervalSeconds": 600, "workDir": "work/", "decisionsDir": "decisions",
            "toolingPlans": ["tooling"], "capabilities": []}


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(common.now()))


def setting(config: dict, key: str) -> object:
    """config value, else this part's default; GROW_<NAME> overrides keys common.DEFAULTS lacks."""
    default = SETTINGS[key]
    env = os.environ.get("GROW_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper())
    if env is not None and key not in common.DEFAULTS:
        if isinstance(default, list):
            return [x.strip() for x in env.split(",") if x.strip()]
        return int(env) if isinstance(default, int) else env
    return config.get(key, default)


# --- item files -------------------------------------------------------------------

@dataclass
class Item:
    meta: dict
    body: str
    path: str                        # repository-relative
    folder: str                      # "open" or "closed"
    errors: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.meta.get("id") or pathlib.PurePosixPath(self.path).stem

    @property
    def state(self) -> str:
        return self.meta.get("state", "")

    def notes(self) -> list[tuple[str, str]]:
        return [m.groups() for m in map(NOTE_RE.match, self.body.splitlines()) if m]


def parse(text: str, path: str, folder: str) -> Item:
    """Parse strictly; every problem is collected in item.errors rather than raised."""
    errors: list[str] = []
    m = re.match(r"---\n(.*?)\n---\n?(.*)\Z", text.replace("\r\n", "\n"), re.S)
    if not m:
        return Item({}, text, path, folder, [f"{path}: no front matter between --- lines"])
    meta: dict = {}
    order: list[str] = []
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or key not in KEYS:
            errors.append(f"{path}: unknown key {key or line!r}")
            continue
        if key in meta:
            errors.append(f"{path}: duplicate key {key}")
            continue
        order.append(key)
        if key in LIST_KEYS:
            if not (value.startswith("[") and value.endswith("]")):
                errors.append(f"{path}: {key} must be a list written [a, b]")
                value = value.strip("[]")
            else:
                value = value[1:-1]
            meta[key] = [v.strip() for v in value.split(",") if v.strip()]
        else:
            meta[key] = value
    if order != sorted(order, key=KEYS.index):
        errors.append(f"{path}: keys out of order; expected order {', '.join(KEYS)}")
    return Item(meta, m.group(2), path, folder, errors)


def render(item: Item) -> str:
    lines = ["---"]
    for key in KEYS:
        if key in item.meta and item.meta[key] not in (None, ""):
            value = item.meta[key]
            lines.append(f"{key}: [{', '.join(value)}]" if key in LIST_KEYS else f"{key}: {value}")
    body = item.body if item.body.endswith("\n") else item.body + "\n"
    return "\n".join(lines) + "\n---\n" + body


def append_note(item: Item, text: str, date: str) -> None:
    body = item.body if item.body.endswith("\n") else item.body + "\n"
    item.body = f"{body}- {date}: {' '.join(text.split())}\n"


# --- sources: the working tree or a git ref (fill reads main's copy) ------------------

class FsSource:
    def __init__(self, root: pathlib.Path):
        self.root = root

    def names(self, folder: str) -> list[str]:
        path = self.root / folder
        return sorted(p.name for p in path.iterdir() if p.is_file()) if path.is_dir() else []

    def read(self, rel: str) -> str | None:
        path = self.root / rel
        return path.read_text(encoding="utf-8") if path.is_file() else None


class RefSource:
    def __init__(self, ref: str, cwd: str | None):
        self.ref, self.cwd = ref, cwd

    def names(self, folder: str) -> list[str]:
        out = git("ls-tree", "--name-only", f"{self.ref}:{folder.rstrip('/')}", cwd=self.cwd, check=False)
        return sorted(out.stdout.split()) if out.returncode == 0 else []

    def read(self, rel: str) -> str | None:
        out = git("show", f"{self.ref}:{rel}", cwd=self.cwd, check=False)
        return out.stdout if out.returncode == 0 else None


@dataclass
class Store:
    config: dict
    source: object
    items: list[Item]

    @property
    def work(self) -> str:
        return setting(self.config, "workDir").strip("/")

    def by_id(self) -> dict[str, Item]:
        return {item.id: item for item in self.items}

    def kinds(self) -> list[str]:
        return list(setting(self.config, "itemKinds")) + list(setting(self.config, "aloneKinds"))

    def decisions(self) -> set[str]:
        folder = setting(self.config, "decisionsDir").strip("/")
        return {pathlib.PurePosixPath(n).stem for n in self.source.names(folder)}

    def need_status(self, need: str, decisions: set[str] | None = None) -> str:
        """'done', 'open' (an unfinished item), 'dropped', or 'unknown' (fail closed: unfinished)."""
        found = self.by_id().get(need)
        if found:
            return {"done": "done", "dropped": "dropped"}.get(found.state, "open")
        stems = self.decisions() if decisions is None else decisions
        if any(s == need or s.startswith(need + "-") for s in stems):
            return "done"
        return "unknown"


def load(config: dict, source) -> Store:
    work = setting(config, "workDir").strip("/")
    items = []
    for folder in ("open", "closed"):
        for name in source.names(f"{work}/{folder}"):
            if name.endswith(".md"):
                rel = f"{work}/{folder}/{name}"
                items.append(parse(source.read(rel) or "", rel, folder))
    return Store(config, source, items)


def open_store(cwd: str | None) -> tuple[Store, pathlib.Path]:
    root = common.toplevel(cwd)
    return load(common.load_config(cwd), FsSource(root)), root


# --- validation -------------------------------------------------------------------------

def validate_item(item: Item, store: Store) -> list[str]:
    p, meta = item.path, item.meta
    errors = list(item.errors)
    if item.errors and not meta:
        return errors
    errors += [f"{p}: missing required key {k}" for k in REQUIRED if not meta.get(k)]
    stem = pathlib.PurePosixPath(p).stem
    if meta.get("id") and meta["id"] != stem:
        errors.append(f"{p}: id {meta['id']} does not match the file name")
    if not ID_RE.match(stem):
        errors.append(f"{p}: invalid ID {stem!r}")
    if meta.get("kind") and meta["kind"] not in store.kinds():
        errors.append(f"{p}: unknown kind {meta['kind']!r}")
    state = meta.get("state")
    allowed = OPEN_STATES if item.folder == "open" else CLOSED_STATES
    if state and state not in allowed:
        errors.append(f"{p}: state {state!r} is not allowed in {item.folder}/ ({', '.join(allowed)})")
    if meta.get("who") and not WHO_RE.match(meta["who"]):
        errors.append(f"{p}: who must be agent, owner or a capability name")
    if meta.get("plan") and not PLAN_RE.match(meta["plan"]):
        errors.append(f"{p}: plan must be <plan>/<package>")
    for key in ("opened", "closed"):
        if meta.get(key) and not DATE_RE.match(meta[key]):
            errors.append(f"{p}: {key} must be YYYY-MM-DD")
    if item.folder == "closed":
        if not meta.get("closed"):
            errors.append(f"{p}: closed item without a closed date")
        if state == "done" and not meta.get("evidence"):
            errors.append(f"{p}: done item without evidence")
    elif meta.get("closed") or meta.get("evidence"):
        errors.append(f"{p}: open item carries closed/evidence")
    if not item.body.lstrip("\n").startswith("Done when:"):
        errors.append(f"{p}: body must start with 'Done when:'")
    if state == "parked" and not any("reopen" in text.lower() for _d, text in item.notes()):
        errors.append(f"{p}: parked item needs a dated note with the reason and a reopen condition")
    return errors


def problems(store: Store, claimed: set[str] | None = None) -> list[str]:
    found: list[str] = []
    seen: dict[str, str] = {}
    decisions = store.decisions()
    for item in store.items:
        found += validate_item(item, store)
        key = item.id.lower()
        if key in seen:
            found.append(f"{item.path}: duplicate ID {item.id} (also {seen[key]})")
        seen.setdefault(key, item.path)
    for item in store.items:
        if item.folder != "open":
            continue
        for need in item.meta.get("needs", []):
            status = store.need_status(need, decisions)
            if status == "unknown":
                found.append(f"{item.path}: dangling need {need} (no item or decision has that ID)")
            elif status == "dropped":
                found.append(f"{item.path}: needs {need}, which was dropped")
            if need == item.id:
                found.append(f"{item.path}: needs itself")
    for item in store.items:
        if item.folder == "closed" and claimed and item.id in claimed:
            found.append(f"{item.path}: closed but still claimed (refs/claims/{item.id})")
    return found


# --- packages and the next-up list -----------------------------------------------------------

@dataclass
class Package:
    name: str
    tooling: bool
    members: list[Item] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    waits: list[str] = field(default_factory=list)


def package_name(item: Item, alone: bool) -> str:
    plan = item.meta.get("plan")
    if alone or not plan:
        return f"{plan}/{item.id}" if plan else item.id
    return plan


def packages(store: Store) -> dict[str, Package]:
    alone = set(setting(store.config, "aloneKinds"))
    tooling = set(setting(store.config, "toolingPlans"))
    decisions = store.decisions()
    groups: dict[str, Package] = {}
    for item in sorted(store.items, key=lambda i: i.id):
        if item.folder != "open" or item.meta.get("who") != "agent" or item.state not in OPEN_STATES:
            continue
        name = package_name(item, item.meta.get("kind") in alone)
        group = groups.setdefault(name, Package(name, name.split("/", 1)[0] in tooling))
        group.members.append(item)
        unfinished = [n for n in item.meta.get("needs", []) if store.need_status(n, decisions) != "done"]
        if item.state == "open" and not unfinished:
            group.ready.append(item.id)
        for need in unfinished:
            if need not in group.waits:
                group.waits.append(need)
        if item.state in ("blocked", "parked"):
            group.waits.append(f"{item.id} ({item.state})")
    return dict(sorted(groups.items()))


def package_line(pkg: Package) -> str:
    line = f"{pkg.name}\tready {len(pkg.ready)} ({', '.join(pkg.ready[:3])})"
    return line + (f"\twaits on {', '.join(pkg.waits)}" if pkg.waits else "")


@dataclass
class Entry:
    name: str
    options: dict


def parse_next_up(text: str) -> list[Entry]:
    """Entries under '## Order'. Raises GrowError listing every malformed line."""
    entries, errors, names = [], [], set()
    in_order = found = False
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^##\s", line):
            in_order = line.strip() == "## Order"
            found = found or in_order
            continue
        if not in_order or not line.startswith("-"):
            continue
        m = ENTRY_RE.match(line.rstrip())
        if not m:
            errors.append(f"line {number}: malformed entry {line.strip()!r}")
            continue
        options = {}
        for token in m.group(2).split():
            key, sep, value = token.partition("=")
            if not sep or key not in ENTRY_OPTIONS or not value or key in options:
                errors.append(f"line {number}: unknown or repeated option {token!r}")
            else:
                options[key] = value
        if m.group(1) in names:
            errors.append(f"line {number}: duplicate name {m.group(1)}")
        names.add(m.group(1))
        entries.append(Entry(m.group(1), options))
    if not found:
        errors.append("no '## Order' section")
    elif not entries and not errors:
        errors.append("the '## Order' section is empty")
    if errors:
        raise GrowError("NEXT-UP.md: " + "; ".join(errors))
    return entries


def expand(entries: list[Entry], pkgs: dict[str, Package]) -> tuple[list[Entry], list[str]]:
    """Replace `rest` with every package not named in the list, product before tooling."""
    named = {e.name for e in entries}
    out, warnings = [], []
    for entry in entries:
        if entry.name == "rest":
            rest = [p for p in pkgs.values() if p.name not in named]
            rest.sort(key=lambda p: (p.tooling, p.name))
            out += [Entry(p.name, dict(entry.options)) for p in rest]
        else:
            if entry.name not in pkgs:
                warnings.append(f"warning: NEXT-UP names unknown package {entry.name}")
            out.append(entry)
    return out, warnings


def read_next_up(store: Store) -> str:
    text = store.source.read(f"{store.work}/NEXT-UP.md")
    if text is None:
        raise GrowError(f"{store.work}/NEXT-UP.md not found")
    return text


# --- remote checks --------------------------------------------------------------------------------

def _fetch(cwd: str | None, config: dict, *specs: str) -> bool:
    proc = git("fetch", "--quiet", "--prune", config["remote"], *specs, cwd=cwd, check=False,
               timeout=float(config["networkSeconds"]))
    if proc.returncode:
        print("warning: fetch failed; using the last fetched refs", file=sys.stderr)
    return proc.returncode == 0


def branches_with(item_id: str, cwd: str | None, store: Store) -> list[str]:
    """Local and remote-tracking branches that hold an item file with this ID."""
    remote = store.config["remote"]
    _fetch(cwd, store.config, f"+refs/heads/*:refs/remotes/{remote}/*")
    refs = git("for-each-ref", "--format=%(refname)", "refs/heads/", f"refs/remotes/{remote}/",
               cwd=cwd).stdout.split()
    hits = []
    targets = [f"{store.work}/{folder}/{item_id}.md" for folder in ("open", "closed")]
    for ref in refs:
        if ref.endswith("/HEAD"):
            continue
        out = git("ls-tree", "--name-only", ref, "--", *targets, cwd=cwd, check=False).stdout.strip()
        if out:
            hits.append(ref.removeprefix("refs/heads/").removeprefix("refs/remotes/"))
    return hits


def claimed_ids(cwd: str | None, config: dict) -> set[str]:
    _fetch(cwd, config, "+refs/claims/*:refs/claims/*")
    out = git("for-each-ref", "--format=%(refname)", "refs/claims/", cwd=cwd).stdout.split()
    names = [r[len("refs/claims/"):] for r in out]
    return {n for n in names if not n.startswith("session/")}


# --- commands -------------------------------------------------------------------------------------

def slug(title: str) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", title.lower()).split()
    out = ""
    for word in words:
        if len(out) + len(word) + 1 > 48:
            break
        out = f"{out}-{word}" if out else word
    return out


def new_item(spec: dict, store: Store, batch_ids: set[str] = frozenset()) -> tuple[Item, list[str]]:
    """Build (not write) an item from an add spec; return it with every problem found."""
    errors = []
    unknown = set(spec) - {"title", "kind", "who", "done_when", "doneWhen", "id", "plan", "needs",
                           "paths", "context"}
    if unknown:
        errors.append(f"unknown fields {', '.join(sorted(unknown))}")
    title = " ".join(str(spec.get("title", "")).split())
    item_id = spec.get("id") or slug(title)
    done = " ".join(str(spec.get("done_when") or spec.get("doneWhen") or "").split())
    for key, value in (("title", title), ("kind", spec.get("kind")), ("who", spec.get("who")),
                       ("done-when", done)):
        if not value:
            errors.append(f"{key} is required")
    meta = {"id": item_id, "title": title, "kind": spec.get("kind") or "", "state": "open",
            "who": spec.get("who") or "", "plan": spec.get("plan") or "",
            "needs": list(spec.get("needs") or []), "paths": list(spec.get("paths") or []), "opened": today()}
    meta = {k: v for k, v in meta.items() if v not in ("", [])}
    context = str(spec.get("context") or "").strip()
    body = f"Done when: {done}\n" + (f"\n{context}\n" if context else "")
    item = Item(meta, body, f"{store.work}/open/{item_id}.md", "open")
    if not item_id or not ID_RE.match(item_id):
        errors.append(f"invalid ID {item_id!r}")
        return item, errors
    errors += validate_item(item, store)
    decisions = store.decisions()
    for need in meta.get("needs", []):
        if need not in batch_ids and store.need_status(need, decisions) == "unknown":
            errors.append(f"needs unknown item or decision {need}")
    return item, [f"{item_id}: {e.split(': ', 1)[-1]}" for e in errors]


def _exists_anywhere(item_id: str, store: Store, cwd: str | None) -> str | None:
    if any(i.id.lower() == item_id.lower() for i in store.items):
        return "this tree"
    hits = branches_with(item_id, cwd, store)
    return ", ".join(hits) if hits else None


def _write(root: pathlib.Path, item: Item) -> pathlib.Path:
    path = root / item.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(item), encoding="utf-8")
    return path


def _spec_from_args(a) -> dict:
    return {"title": a.title, "kind": a.kind, "who": a.who, "done_when": a.done_when, "id": a.id,
            "plan": a.plan, "needs": a.needs, "paths": a.paths, "context": a.context}


def cmd_add(a, cwd) -> int:
    return _add_all([_spec_from_args(a)], cwd)


def cmd_add_batch(a, cwd) -> int:
    try:
        specs = json.loads(pathlib.Path(a.file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GrowError(f"cannot read batch {a.file}: {exc}")
    if not isinstance(specs, list) or not all(isinstance(s, dict) for s in specs):
        raise GrowError("a batch is a JSON list of add objects")
    return _add_all(specs, cwd)


def _add_all(specs: list[dict], cwd) -> int:
    store, root = open_store(cwd)
    batch_ids = {s.get("id") or slug(str(s.get("title", ""))) for s in specs}
    built, errors, seen = [], [], set()
    for spec in specs:
        item, errs = new_item(spec, store, batch_ids)
        errors += errs
        if item.id.lower() in seen:
            errors.append(f"{item.id}: appears twice in the batch")
        seen.add(item.id.lower())
        if not errs:
            where = _exists_anywhere(item.id, store, cwd)
            if where:
                errors.append(f"{item.id}: ID already exists in {where}")
        built.append(item)
    if errors:
        raise GrowError("nothing added:\n  " + "\n  ".join(errors))
    written = []
    try:
        for item in built:
            written.append(_write(root, item))
    except OSError as exc:
        for path in written:
            path.unlink(missing_ok=True)
        raise GrowError(f"write failed, nothing added: {exc}", common.EXIT_HOST)
    for item in built:
        print(f"added {item.path}")
    return EXIT_OK


def cmd_search(a, cwd) -> int:
    store, _root = open_store(cwd)
    terms = [t.lower() for t in a.terms]
    for item in store.items:
        text = f"{item.meta.get('title', '')}\n{item.body}".lower()
        if all(t in text for t in terms):
            print(f"{item.id}\t{item.state}\t{item.meta.get('title', '')}")
    return EXIT_OK


def cmd_list(a, cwd) -> int:
    store, _root = open_store(cwd)
    for item in store.items:
        m = item.meta
        if (not a.all and item.folder != "open") or (a.state and item.state != a.state) \
                or (a.plan and m.get("plan") != a.plan) or (a.who and m.get("who") != a.who):
            continue
        print("\t".join([item.id, item.state, m.get("who", ""), m.get("plan", "-"), m.get("title", "")]))
    return EXIT_OK


def find(store: Store, item_id: str) -> Item:
    item = store.by_id().get(item_id)
    if not item:
        raise GrowError(f"no item {item_id}")
    return item


def cmd_show(a, cwd) -> int:
    store, root = open_store(cwd)
    print((root / find(store, a.id).path).read_text(encoding="utf-8"), end="")
    return EXIT_OK


def cmd_note(a, cwd) -> int:
    store, root = open_store(cwd)
    item = find(store, a.id)
    append_note(item, " ".join(a.text), today())
    _write(root, item)
    print(f"noted {item.path}")
    return EXIT_OK


def _move(root: pathlib.Path, item: Item, folder: str, store: Store) -> None:
    old = root / item.path
    item.folder = folder
    item.path = f"{store.work}/{folder}/{item.id}.md"
    _write(root, item)
    old.unlink()


def check_evidence(evidence: str, root: pathlib.Path, cwd, config: dict) -> str:
    """A SHA reachable from main, or an existing landing note. Returns the stored form."""
    if SHA_RE.match(evidence):
        main = f"refs/remotes/{config['remote']}/{config['mainBranch']}"
        _fetch(cwd, config, f"+refs/heads/{config['mainBranch']}:{main}")
        full = rev(evidence, cwd)
        if full and rev(main, cwd) and \
                git("merge-base", "--is-ancestor", full, main, cwd=cwd, check=False).returncode == 0:
            return evidence
        if not (root / evidence).is_file():
            raise GrowError(f"evidence {evidence} is not a commit reachable from main")
    path = (root / evidence).resolve()
    if not path.is_file() or not path.is_relative_to(root.resolve()):
        raise GrowError(f"evidence {evidence} is neither a commit on main nor an existing landing note")
    return path.relative_to(root.resolve()).as_posix()


def cmd_close(a, cwd) -> int:
    store, root = open_store(cwd)
    item = find(store, a.id)
    if item.folder != "open":
        raise GrowError(f"{a.id} is already closed")
    if a.dropped == bool(a.evidence):
        raise GrowError("give exactly one of --evidence or --dropped")
    if a.dropped:
        if not a.reason:
            raise GrowError("--dropped needs --reason")
        item.meta.update(state="dropped", closed=today())
        append_note(item, f"dropped: {a.reason}", today())
    else:
        item.meta.update(state="done", closed=today(), evidence=check_evidence(a.evidence, root, cwd, store.config))
    _move(root, item, "closed", store)
    if item.id in claimed_ids(cwd, store.config):
        print(f"warning: {item.id} is still claimed; release the claim", file=sys.stderr)
    print(f"closed {item.id} ({item.state}) -> {item.path}")
    return EXIT_OK


def cmd_reopen(a, cwd) -> int:
    store, root = open_store(cwd)
    item = find(store, a.id)
    if item.folder != "closed":
        raise GrowError(f"{a.id} is not closed")
    for key in ("closed", "evidence"):
        item.meta.pop(key, None)
    item.meta["state"] = "open"
    append_note(item, "reopened" + (f": {a.reason}" if a.reason else ""), today())
    _move(root, item, "open", store)
    print(f"reopened {item.id} -> {item.path}")
    return EXIT_OK


def cmd_packages(a, cwd) -> int:
    store, _root = open_store(cwd)
    for pkg in packages(store).values():
        print(package_line(pkg))
    return EXIT_OK


def main_store(cwd: str | None, config: dict) -> Store:
    """Items as main has them, after a fetch (fill reads main's copy, never the working tree)."""
    main = f"refs/remotes/{config['remote']}/{config['mainBranch']}"
    _fetch(cwd, config, f"+refs/heads/{config['mainBranch']}:{main}")
    if not rev(main, cwd):
        raise GrowError(f"cannot read {main}; is the remote reachable?", common.EXIT_HOST)
    return load(config, RefSource(main, cwd))


def cmd_ready(a, cwd) -> int:
    """The ranked fill list: expanded next-up order with each entry's ready items and claims."""
    config = common.load_config(cwd)
    store = main_store(cwd, config) if a.main else open_store(cwd)[0]
    pkgs = packages(store)
    entries, warnings = expand(parse_next_up(read_next_up(store)), pkgs)
    for w in warnings:
        print(w, file=sys.stderr)
    claimed = claimed_ids(cwd, config)
    for rank, entry in enumerate(entries, 1):
        pkg = pkgs.get(entry.name)
        opts = " ".join(f"{k}={v}" for k, v in entry.options.items())
        if not pkg:
            status = "unknown package"
        elif not pkg.ready:
            status = "no ready items" + (f"; waits on {', '.join(pkg.waits)}" if pkg.waits else "")
        else:
            held = sorted(m.id for m in pkg.members if m.id in claimed)
            status = f"ready {len(pkg.ready)} ({', '.join(pkg.ready[:3])})" + \
                     (f"; claimed {', '.join(held)}" if held else "")
        print("\t".join(x for x in (str(rank), entry.name, opts, status) if x))
    return EXIT_OK


def cmd_check(a, cwd) -> int:
    store, _root = open_store(cwd)
    found = problems(store, claimed_ids(cwd, store.config))
    text = store.source.read(f"{store.work}/NEXT-UP.md")
    if text is not None:
        try:
            _e, warnings = expand(parse_next_up(text), packages(store))
            for w in warnings:
                print(w, file=sys.stderr)
        except GrowError as exc:
            found.append(str(exc))
    for line in found:
        print(line)
    if found:
        print(f"{len(found)} problem(s)", file=sys.stderr)
        return EXIT_VERDICT
    print(f"{len(store.items)} items ok")
    return EXIT_OK


# --- entry point ------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grow items")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("add", "new"):
        s = sub.add_parser(name)
        s.add_argument("title")
        s.add_argument("--kind", required=True)
        s.add_argument("--who", required=True)
        s.add_argument("--done-when", required=True)
        s.add_argument("--id")
        s.add_argument("--plan")
        s.add_argument("--needs", nargs="*", default=[])
        s.add_argument("--paths", nargs="*", default=[])
        s.add_argument("--context")
    sub.add_parser("add-batch").add_argument("file")
    sub.add_parser("search").add_argument("terms", nargs="+")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.add_argument("--state")
    ls.add_argument("--plan")
    ls.add_argument("--who")
    sub.add_parser("show").add_argument("id")
    n = sub.add_parser("note")
    n.add_argument("id")
    n.add_argument("text", nargs="+")
    c = sub.add_parser("close")
    c.add_argument("id")
    c.add_argument("--evidence")
    c.add_argument("--dropped", action="store_true")
    c.add_argument("--reason")
    r = sub.add_parser("reopen")
    r.add_argument("id")
    r.add_argument("--reason")
    sub.add_parser("packages")
    sub.add_parser("ready").add_argument("--main", action="store_true")
    sub.add_parser("check")
    return p


COMMANDS = {"add": cmd_add, "new": cmd_add, "add-batch": cmd_add_batch, "search": cmd_search,
            "list": cmd_list, "show": cmd_show, "note": cmd_note, "close": cmd_close, "reopen": cmd_reopen,
            "packages": cmd_packages, "ready": cmd_ready, "check": cmd_check}


def main(argv: list[str], cwd: str | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args, cwd)
    except GrowError as exc:
        return common.fail(str(exc), exc.code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
