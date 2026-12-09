"""Scenarios S-09-1, S-09-2 and S-09-9 (spec/09-machines-and-notices.md): machine records and lanes."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import types

from helpers import KIT, RepoTest, sh

from grow import claims, fill, machines
from grow.common import read_record

BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); from grow import machines; "
        "sys.exit(machines.main(sys.argv[3:], cwd=sys.argv[2]))")


class MachinesTest(RepoTest):
    def run_machines(self, path, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = machines.main(list(argv), cwd=str(path))
        return code, out.getvalue(), err.getvalue()

    def remote_record(self, machine: str) -> dict | None:
        ref = f"refs/machines/{machine}"
        sh("git", "fetch", "-q", "origin", f"+{ref}:{ref}", cwd=self.repo)
        return read_record(ref, cwd=str(self.repo))

    def test_S_09_1_first_registration_wins(self):
        other = self.clone("other")
        procs = [subprocess.Popen([sys.executable, "-c", BOOT, str(KIT), str(path), "register"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for path in (self.repo, other)]
        results = [p.communicate(timeout=60) for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0], results)
        names = {out.strip() for out, _err in results}
        self.assertEqual(len(names), 1, results)
        refs = sh("git", "ls-remote", str(self.remote), "refs/machines/*", cwd=self.tmp).splitlines()
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.remote_record("m-test00000001")["nickname"], names.pop())
        # the local marker makes a later run a no-op that prints the same nickname
        code, out, _ = self.run_machines(self.repo, "register")
        self.assertEqual((code, out.strip()), (0, self.remote_record("m-test00000001")["nickname"]))

    def test_S_09_2_hostname_not_stored(self):
        code, _out, err = self.run_machines(self.repo, "register", "--capabilities", "web")
        self.assertEqual(code, 0, err)
        record = self.remote_record("m-test00000001")
        self.assertRegex(record["hostHash"], r"^[0-9a-f]{12}$")
        self.assertEqual(record["hostHash"], machines.host_hash("grow"))
        raw = sh("git", "log", "-1", "--format=%B", "refs/machines/m-test00000001", cwd=self.repo)
        self.assertNotIn(machines.hostname(), raw)
        self.assertNotIn("hostname", raw)
        self.assertEqual(sh("git", "ls-tree", "refs/machines/m-test00000001", cwd=self.repo), "")
        self.assertIn(record["nickname"], ("mac", "linux", "linux-vm", "windows", "other"))

    def test_S_09_9_capability_gate(self):
        code, _out, err = self.run_machines(self.repo, "register", "--capabilities", "web")
        self.assertEqual(code, 0, err)
        caps = fill.capabilities(claims.Ctx(str(self.repo)))
        self.assertEqual(caps, {"web"})
        self.assertEqual(self.run_machines(self.repo, "can", "simulator")[0], 1)
        self.assertEqual(self.run_machines(self.repo, "can", "web")[0], 0)
        pkg = types.SimpleNamespace(members=[types.SimpleNamespace(id="sim-1", meta={})], ready=["sim-1"])
        entry = types.SimpleNamespace(name="sim-work", options={"where": "simulator"})
        pick, skipped = fill.choose([entry], {"sim-work": pkg}, caps, set(), set(), set())
        self.assertIsNone(pick)
        self.assertEqual(skipped, ["sim-work: needs where=simulator"])

    def test_nickname_unique_and_resolve(self):
        self.run_machines(self.repo, "register", "--nickname", "laptop", "--alias", "lap")
        other = self.clone("other")
        os.environ["GROW_MACHINE"] = "m-test00000002"
        code, _out, err = self.run_machines(other, "register", "--nickname", "laptop")
        self.assertEqual(code, 1)
        self.assertIn("taken", err)
        code, out, _ = self.run_machines(other, "register")
        self.assertEqual(code, 0)
        found = machines.all_machines(claims.Ctx(str(other)))
        self.assertEqual(machines.resolve("lap", found), ("m-test00000001", None))
        self.assertEqual(machines.resolve("laptop", found)[0], "m-test00000001")
        self.assertEqual(machines.resolve(out.strip(), found)[0], "m-test00000002")
        name, warning = machines.resolve("nobody", found)
        self.assertEqual(name, "nobody")
        self.assertIn("unknown", warning)

    def test_cloned_machine_reported(self):
        self.run_machines(self.repo, "register")
        other = self.clone("other")  # same GROW_MACHINE, different host
        with mock_hostname("another-host.example.invalid"):
            code, out, err = self.run_machines(other, "register")
        self.assertEqual(code, 0)
        self.assertIn("cloned machine", err)


@contextlib.contextmanager
def mock_hostname(name: str):
    original = machines.hostname
    machines.hostname = lambda: name
    try:
        yield
    finally:
        machines.hostname = original
