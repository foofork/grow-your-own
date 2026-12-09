"""Scenarios S-03-1 … S-03-7 (spec/03-work-items.md), plus check and close coverage."""
from __future__ import annotations

import contextlib
import io
import json
import os
from unittest import mock

from helpers import RepoTest, sh

from grow import claims, fill, items

TODAY = "2026-12-05"


def item_text(item_id: str, plan: str = "p/a", state: str = "open", needs: str = "",
              who: str = "agent", kind: str = "bug", extra: str = "") -> str:
    lines = ["---", f"id: {item_id}", f"title: Item {item_id}", f"kind: {kind}", f"state: {state}",
             f"who: {who}", f"plan: {plan}"]
    if needs:
        lines.append(f"needs: [{needs}]")
    lines.append("opened: 2026-12-01")
    lines += [extra] if extra else []
    return "\n".join(lines + ["---", f"Done when: {item_id} works.", ""])


class ItemsTest(RepoTest):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(items, "today", lambda: TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cmd(self, module, *argv: str, path=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv), cwd=str(path or self.repo))
        return code, out.getvalue(), err.getvalue()

    def items_cmd(self, *argv: str, path=None):
        return self.run_cmd(items, *argv, path=path)

    def push_main(self, files: dict[str, str]) -> str:
        sha = self.commit(self.repo, files, "items")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        return sha

    # --- scenarios -------------------------------------------------------------------

    def test_S_03_1_duplicate_id_on_another_branch(self):
        sh("git", "checkout", "-q", "-b", "feature/x", cwd=self.repo)
        self.commit(self.repo, {"work/open/search-timeout.md": item_text("search-timeout")})
        sh("git", "push", "-q", "origin", "feature/x", cwd=self.repo)
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        sh("git", "branch", "-q", "-D", "feature/x", cwd=self.repo)  # only the remote has it
        code, _out, err = self.items_cmd("add", "Search times out", "--id", "search-timeout",
                                         "--kind", "bug", "--who", "agent", "--done-when", "fast")
        self.assertEqual(code, 1, err)
        self.assertIn("feature/x", err)
        self.assertFalse((self.repo / "work/open/search-timeout.md").exists())

    def test_S_03_2_batch_is_atomic(self):
        batch = [{"title": "First thing", "kind": "bug", "who": "agent", "done_when": "a"},
                 {"title": "Second thing", "kind": "check", "who": "agent", "done_when": "b",
                  "needs": ["first-thing"]},
                 {"title": "Third thing", "kind": "wish", "who": "agent", "done_when": "c"}]
        path = self.tmp / "batch.json"
        path.write_text(json.dumps(batch))
        code, _out, err = self.items_cmd("add-batch", str(path))
        self.assertEqual(code, 1, err)
        self.assertIn("unknown kind 'wish'", err)
        self.assertFalse((self.repo / "work").exists())
        batch[2]["kind"] = "follow-up"
        path.write_text(json.dumps(batch))
        code, _out, err = self.items_cmd("add-batch", str(path))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(list((self.repo / "work/open").glob("*.md"))), 3)
        self.assertEqual(self.items_cmd("check")[0], 0)

    def test_S_03_3_close_needs_evidence(self):
        code, _o, err = self.items_cmd("add", "Fix it", "--kind", "bug", "--who", "agent", "--done-when", "x")
        self.assertEqual(code, 0, err)
        self.push_main({})
        code, _o, err = self.items_cmd("close", "fix-it", "--evidence", "deadbeef")
        self.assertEqual(code, 1, err)
        self.assertTrue((self.repo / "work/open/fix-it.md").exists())
        self.assertFalse((self.repo / "work/closed/fix-it.md").exists())
        # a commit not on main is refused too; one on main closes it
        main_sha = sh("git", "rev-parse", "HEAD", cwd=self.repo)
        sh("git", "checkout", "-q", "-b", "side", cwd=self.repo)
        side = self.commit(self.repo, {"side.txt": "x"})
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.assertEqual(self.items_cmd("close", "fix-it", "--evidence", side[:10])[0], 1)
        code, _o, err = self.items_cmd("close", "fix-it", "--evidence", main_sha[:12])
        self.assertEqual(code, 0, err)
        text = (self.repo / "work/closed/fix-it.md").read_text()
        self.assertIn("state: done", text)
        self.assertIn(f"closed: {TODAY}", text)
        self.assertIn(f"evidence: {main_sha[:12]}", text)
        self.assertEqual(self.items_cmd("check")[0], 0)

    def test_S_03_4_package_readiness(self):
        self.commit(self.repo, {"work/open/A.md": item_text("A", needs="B"),
                                "work/open/B.md": item_text("B", plan="p/b"),
                                "work/open/C.md": item_text("C")})
        code, out, err = self.items_cmd("packages")
        self.assertEqual(code, 0, err)
        line = next(x for x in out.splitlines() if x.startswith("p/a\t"))
        self.assertIn("ready 1 (C)", line)
        self.assertIn("waits on B", line)

    def test_S_03_5_rest_ordering(self):
        self.commit(self.repo, {"work/open/a1.md": item_text("a1", plan="p/a"),
                                "work/open/t1.md": item_text("t1", plan="t/c"),
                                "work/open/b1.md": item_text("b1", plan="p/b"),
                                ".grow/config.json": json.dumps({"toolingPlans": ["t"]})})
        store, _root = items.open_store(str(self.repo))
        entries = items.parse_next_up("## Order\n### Now\n- `p/a` effort=high\n- `rest`\n")
        expanded, warnings = items.expand(entries, items.packages(store))
        self.assertEqual([e.name for e in expanded], ["p/a", "p/b", "t/c"])
        self.assertEqual(warnings, [])

    def test_S_03_6_fill_disabled(self):
        self.push_main({"work/open/a1.md": item_text("a1"), "work/NEXT-UP.md": "## Order\n- `p/a`\n"})
        code, out, _err = self.run_cmd(fill, "--disable", "maintenance window")
        self.assertEqual(code, 0)
        state = json.loads((self.repo / ".git/grow/fill-disabled").read_text())
        self.assertEqual(state["reason"], "maintenance window")
        self.assertEqual(set(state), {"at", "by", "reason"})
        code, out, _err = self.run_cmd(fill, "--apply")
        self.assertEqual(code, 0)
        self.assertIn("disabled", out)
        self.assertEqual(sh("git", "ls-remote", str(self.remote), "refs/claims/*", cwd=self.tmp), "")
        self.assertEqual(self.run_cmd(fill, "--disable", "  ")[0], 1)
        self.run_cmd(fill, "--enable")
        self.assertFalse((self.repo / ".git/grow/fill-disabled").exists())

    def test_S_03_7_fill_skips_claimed_work(self):
        self.push_main({"work/open/a1.md": item_text("a1", plan="p/a"),
                        "work/open/b1.md": item_text("b1", plan="p/b"),
                        "work/open/c1.md": item_text("c1", plan="p/c"),
                        "work/NEXT-UP.md": "## Order\n- `p/a`\n- `p/b`\n- `p/c`\n"})
        other = self.clone("other")
        os.environ["GROW_MACHINE"] = "m-bbbbbbbbbbbb"
        os.environ["GROW_SESSION"] = "s-other"
        self.assertEqual(self.run_cmd(claims, "claim", "a1", "--branch", "a", "--note", "mine", path=other)[0], 0)
        os.environ["GROW_MACHINE"] = "m-test00000001"
        os.environ["GROW_SESSION"] = "s-test"
        os.environ["GROW_MAX_AGENTS"] = "1"
        code, out, err = self.run_cmd(fill, "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("skip p/a: claimed: a1", out)
        self.assertIn("launch p/b as p-b: b1", out)
        self.assertNotIn("p/c", out.split("launch p/b")[1])
        refs = sh("git", "ls-remote", str(self.remote), "refs/claims/*", cwd=self.tmp)
        self.assertIn("refs/claims/b1", refs)
        self.assertNotIn("refs/claims/c1", refs)
        record = claims.read_record("refs/claims/b1", cwd=str(self.repo))
        self.assertEqual((record["by"], record["branch"]), ("m-test00000001", "p-b"))

    # --- further contract coverage -------------------------------------------------------

    def test_fill_plan_honours_where_needs_and_max_agents(self):
        self.push_main({"work/open/a1.md": item_text("a1", plan="p/a"),
                        "work/open/b1.md": item_text("b1", plan="p/b", needs="b0"),
                        "work/open/b0.md": item_text("b0", plan="p/z", who="owner"),
                        "work/open/c1.md": item_text("c1", plan="p/c"),
                        "work/open/d1.md": item_text("d1", plan="p/d"),
                        "work/NEXT-UP.md": "## Order\n- `p/a` where=gpu\n- `p/b`\n- `rest`\n"})
        os.environ["GROW_MAX_AGENTS"] = "2"
        code, out, err = self.run_cmd(fill)
        self.assertEqual(code, 0, err)
        self.assertIn("skip p/a: needs where=gpu", out)
        self.assertIn("skip p/b: no ready items", out)
        self.assertIn("plan p/c as p-c", out)
        self.assertIn("plan p/d as p-d", out)
        self.assertIn("no room", out)
        self.assertEqual(sh("git", "ls-remote", str(self.remote), "refs/claims/*", cwd=self.tmp), "")
        os.environ["GROW_CAPABILITIES"] = "gpu"
        self.assertIn("plan p/a as p-a", self.run_cmd(fill)[1])

    def test_fill_capacity_refusal_exits_0_other_refusal_exits_1(self):
        self.push_main({"work/open/a1.md": item_text("a1"), "work/NEXT-UP.md": "## Order\n- `p/a`\n"})

        def capacity(ctx, pick):
            raise fill.Refused("host full", capacity=True)

        with mock.patch.object(fill, "launch", capacity):
            self.assertEqual(self.run_cmd(fill, "--apply")[0], 0)

        def other(ctx, pick):
            raise fill.Refused("brief refused")

        with mock.patch.object(fill, "launch", other):
            self.assertEqual(self.run_cmd(fill, "--apply")[0], 1)

    def test_fill_starts_agents_through_launch(self):
        self.push_main({"work/open/a1.md": item_text("a1"), "work/NEXT-UP.md": "## Order\n- `p/a`\n"})
        from grow import trees
        calls = []
        with mock.patch.dict(os.environ, {"GROW_FILL_LAUNCH": "agents"}), \
                mock.patch.object(trees, "main_launch", lambda argv: calls.append(argv) or 0):
            code, *_ = self.run_cmd(fill, "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [["p-a", "--package", "p/a"]])
        with mock.patch.dict(os.environ, {"GROW_FILL_LAUNCH": "agents"}), \
                mock.patch.object(trees, "main_launch", lambda argv: 75):
            self.assertEqual(self.run_cmd(fill, "--apply")[0], 0)  # waiting for room is not a failure

    def test_fill_reads_main_not_the_working_tree(self):
        self.push_main({"work/open/a1.md": item_text("a1"), "work/NEXT-UP.md": "## Order\n- `p/a`\n"})
        self.commit(self.repo, {"work/open/z1.md": item_text("z1", plan="p/z"),
                                "work/NEXT-UP.md": "## Order\n- `p/z`\n"})
        out = self.run_cmd(fill)[1]
        self.assertIn("plan p/a", out)
        self.assertNotIn("p/z", out)

    def test_check_reports_every_problem(self):
        self.commit(self.repo, {
            "work/open/A.md": item_text("A", needs="ghost"),
            "work/open/B.md": item_text("B", extra="colour: red"),
            "work/open/P.md": item_text("P", state="parked"),
            "work/closed/D.md": item_text("D", state="done", extra="closed: 2026-12-02\nevidence: abc1234"),
            "work/closed/A.md": item_text("A", state="dropped", extra="closed: 2026-12-02"),
        })
        os.environ["GROW_MACHINE"] = "m-bbbbbbbbbbbb"
        self.assertEqual(self.run_cmd(claims, "claim", "D", "--branch", "d", "--note", "x")[0], 0)
        code, out, _err = self.items_cmd("check")
        self.assertEqual(code, 1)
        for expected in ("dangling need ghost", "unknown key 'colour'", "parked item needs",
                         "closed but still claimed", "duplicate ID A"):
            self.assertIn(expected, out)

    def test_next_up_errors(self):
        for text in ("## Order\n", "nothing", "## Order\n- `a` size=big\n", "## Order\n- `a`\n- `a`\n",
                     "## Order\n- a\n"):
            with self.assertRaises(items.GrowError, msg=text):
                items.parse_next_up(text)
        entries, warnings = items.expand(items.parse_next_up("## Order\n- `nope`\n"), {})
        self.assertEqual(len(warnings), 1)

    def test_note_search_reopen(self):
        self.items_cmd("add", "Slow search", "--kind", "bug", "--who", "agent", "--done-when", "fast",
                       "--plan", "s/r", "--paths", "src/search")
        self.assertEqual(self.items_cmd("note", "slow-search", "profiled", "it")[0], 0)
        self.assertIn(f"- {TODAY}: profiled it", (self.repo / "work/open/slow-search.md").read_text())
        self.assertIn("slow-search", self.items_cmd("search", "SEARCH", "profiled")[1])
        self.assertEqual(self.items_cmd("search", "search", "absent")[1], "")
        self.assertEqual(self.items_cmd("close", "slow-search", "--dropped", "--reason", "dup")[0], 0)
        self.assertEqual(self.items_cmd("reopen", "slow-search", "--reason", "back")[0], 0)
        text = (self.repo / "work/open/slow-search.md").read_text()
        self.assertIn("state: open", text)
        self.assertNotIn("closed:", text)
        self.assertEqual(self.items_cmd("check")[0], 0, self.items_cmd("check"))
