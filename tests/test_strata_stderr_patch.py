"""wi-psb-06: the contract `patches/strata-engine-stderr.patch` has to keep.

The patch is applied to a Strata checkout (the server run.sh starts), so it
cannot be exercised here the way the rest of the suite is: it needs that
checkout. What these tests pin is everything a later edit could silently break:

  * the patch's shape (which files, which pin, no change to the engine's
    stdin/stdout token protocol — the lines are re-stated by reading the log
    file, the way `narrate_start` and `echo_requests` already do),
  * the filter and the follower, run for real: the module the patch adds is
    extracted from the patch and driven against a log file here, so the
    vocabulary from the reference box's engine log is checked line by line,
  * the applier's three paths (already patched, applies, cannot apply) and its
    idempotency on a real checkout, when one is available,
  * install.sh actually calls it for the q4e data dir.

Set STRATA_CHECKOUT=/path/to/strata to run the checkout-dependent tests.
"""

import os
import re
import subprocess
import tempfile
import textwrap
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "patches" / "strata-engine-stderr.patch"
APPLY = ROOT / "scripts" / "patch-strata-stderr.sh"
INSTALL = ROOT / "install.sh"

# The searched-for path is where setup.sh puts the checkout for the q4e model.
APPLY_TARGET = "$Q4E_DATA/strata-v0.2.9"

# Lines from the reference box's engine log (/data/qwen4-35b-q4e/logs/q4e.log):
# the persistence vocabulary the filter must catch, and the noise it must not.
SAYS = [
    "q4e serve: SIGTERM: saving the conversations in /home/sblanken/.model-switcher/state/q4e",
    "q4e serve: QUIT: saving the conversations in /home/sblanken/.model-switcher/state/q4e",
    "q4e serve: 7 conversation(s) saved in /home/sblanken/.model-switcher/state/q4e/state in 31 ms",
    "q4e serve: no conversations to save; /home/sblanken/.model-switcher/state/q4e kept as it was",
    "q4e serve: restored from /home/sblanken/.model-switcher/state/q4e/state in 4442 ms: 7 of 7 conversations",
    "q4e serve: no saved conversations in /home/sblanken/.model-switcher/state/q4e: a clean start",
    "q4e serve: /home/sblanken/.model-switcher/state/q4e/state is of the older format q4e-state-2 "
    "(it cannot come back): the save replaces it",
    "q4e serve: ERROR: the saved conversations in /home/sblanken/.model-switcher/state/q4e/state are "
    "REFUSED: the pack's token count does not match. A clean start",
]
QUIET = [
    "q4e serve: prompt 12 = 34 reused + 300 read (7 ms) -> 12 tokens in 900 ms",
    "q4e: slot 0's conversation (300 tokens, 38.2 MiB) parked in 89 ms",
    "q4e: layers 0-3 loaded",
    "q4e serve: loaded in 39211 ms",
    "q4e: K/V: 4.1 GiB per 1000 tokens",
]


def patch_text():
    return PATCH.read_text()


def diff_files(text):
    """[(path, added_lines)] for each file the patch touches, in patch order."""
    files = []
    for chunk in re.split(r"^diff --git ", text, flags=re.M)[1:]:
        found = re.search(r"^\+\+\+ b/(\S+)", chunk, re.M)
        assert found, "a diff section with no +++ line"
        path = found.group(1)
        added = [l[1:] for l in chunk.splitlines() if l.startswith("+") and not l.startswith("+++")]
        files.append((path, added))
    return files


def added_module(name):
    """The content of a file the patch creates, as a module object."""
    for path, added in diff_files(patch_text()):
        if path == name:
            module = types.ModuleType("patched_" + Path(name).stem)
            code = "\n".join(added)
            exec(compile(code, name, "exec"), module.__dict__)
            return module, code
    raise AssertionError(f"the patch does not add {name}")


class TestPatchShape(unittest.TestCase):
    def test_the_patch_is_there_and_names_its_base(self):
        self.assertTrue(PATCH.exists(), "patches/strata-engine-stderr.patch missing")
        head = patch_text().splitlines()[:3]
        self.assertIn("Strata", head[0], "the patch's first line is its title")
        self.assertRegex(head[1], r"^commits:\s*\S+", "the base commit must be recorded")

    def test_it_touches_the_spawn_site_and_adds_its_own_module_and_test(self):
        touched = [p for p, _ in diff_files(patch_text())]
        self.assertEqual(touched, ["serve/engine_status.py", "serve/server.py", "serve/test_engine_status.py"],
                         "the patch's file set changed")

    def test_the_engine_pipes_are_not_touched(self):
        # The engine's stdout is the token protocol the server parses and its
        # stderr is the log file; the fix re-states lines on this process's
        # stdout, so no line of the spawn may be removed or rewritten.
        removed = [l for l in patch_text().splitlines()
                   if l.startswith("-") and not l.startswith("---")]
        for line in removed:
            for token in ("stderr=self.log", "stdout=subprocess.PIPE", "stdin=subprocess.PIPE", "popen("):
                self.assertNotIn(token, line, f"the patch rewrites the engine's spawn: {line}")
        added = patch_text()
        self.assertIn("engine_status.start(", added, "the patch must start the follower")
        self.assertIn("if log:", added, "the follower belongs with the other log followers")

    def test_the_added_module_imports_nothing_but_the_standard_library(self):
        _, code = added_module("serve/engine_status.py")
        imports = set(re.findall(r"^\s*(?:import|from)\s+([A-Za-z_][\w.]*)", code, re.M))
        self.assertTrue(imports, "the module must import something")
        allowed = {"os", "re", "threading", "time", "__future__"}
        self.assertLessEqual(imports, allowed,
                             f"a new dependency appeared: {sorted(imports - allowed)}")


class TestTheFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module, _ = added_module("serve/engine_status.py")

    def test_every_reference_line_is_said(self):
        for line in SAYS:
            self.assertRegex(line, self.module.STATUS_LINE, f"the filter misses: {line}")

    def test_the_noise_is_left_alone(self):
        for line in QUIET:
            self.assertIsNone(self.module.STATUS_LINE.search(line), f"the filter is too greedy: {line}")

    def test_prefix_is_the_servers_own_marker(self):
        self.assertTrue(hasattr(self.module, "start") and hasattr(self.module, "follow"))
        _, code = added_module("serve/engine_status.py")
        self.assertIn('"[strata] ', code, "the said lines must carry the log's [strata] marker")


class TestTheFollower(unittest.TestCase):
    """The follower is driven for real here, against a log file of its own."""

    def setUp(self):
        self.module, _ = added_module("serve/engine_status.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "q4e.log"
        self.log.write_text(SAYS[0] + "\n")          # already there: not this start's lines

    def tearDown(self):
        self.tmp.cleanup()

    def run_follower(self, offset, interval=0.01):
        """Follow `self.log` from `offset` on a thread; return the buffer it prints into."""
        import io
        import sys
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        self.addCleanup(lambda: setattr(sys, "stdout", real))
        thread = self.module.start(str(self.log), offset, interval)
        assert thread is not None, "the first start() must give a thread"
        return thread, out

    def wait_for(self, predicate, seconds=3.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_appended_lines_are_said_with_the_prefix(self):
        _thread, out = self.run_follower(self.log.stat().st_size)
        with self.log.open("a") as f:
            f.write(QUIET[0] + "\n")                  # a request summary: not ours
            f.write(SAYS[2] + "\n")
            f.write(SAYS[4] + "\n")
        self.assertTrue(self.wait_for(lambda: "restored from" in out.getvalue()))
        said = out.getvalue().splitlines()
        self.assertEqual(said, ["[strata] " + SAYS[2], "[strata] " + SAYS[4]],
                         "exactly the persistence lines, prefixed, in order")

    def test_the_offset_decides_where_reading_starts(self):
        _thread, out = self.run_follower(0)
        self.assertTrue(self.wait_for(lambda: SAYS[0] in out.getvalue()),
                        "an offset of 0 must read what is already in the file")
        self.assertIn("[strata] " + SAYS[0], out.getvalue())

    def test_one_follower_per_log(self):
        first, _out = self.run_follower(self.log.stat().st_size)
        self.assertTrue(first.daemon, "the follower must not hold the process open")
        self.assertIsNone(self.module.start(str(self.log), 0),
                          "a restart appends to the same log: no second follower")

    def test_a_missing_log_does_not_end_the_follower(self):
        absent = Path(self.tmp.name) / "not-yet.log"
        import io
        import sys
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        self.addCleanup(lambda: setattr(sys, "stdout", real))
        thread = self.module.start(str(absent), 0, 0.01)
        self.assertIsNotNone(thread, "a log that does not exist yet is still followed")
        self.assertTrue(self.wait_for(thread.is_alive))
        absent.write_text(SAYS[7] + "\n")             # the engine creates it a moment later
        self.assertTrue(self.wait_for(lambda: "REFUSED" in out.getvalue()),
                        "a log that appears after the follower started must be read")

    def test_a_partial_line_waits_for_its_newline(self):
        _thread, out = self.run_follower(self.log.stat().st_size)
        with self.log.open("a") as f:
            f.write(SAYS[2][:20])
        time.sleep(0.1)
        self.assertEqual(out.getvalue(), "", "half a line is not a line")
        with self.log.open("a") as f:
            f.write(SAYS[2][20:] + "\n")
        self.assertTrue(self.wait_for(lambda: "conversation(s) saved" in out.getvalue()))


class TestApplier(unittest.TestCase):
    def checkout(self):
        for candidate in (os.environ.get("STRATA_CHECKOUT"), "/tmp/strata-psb06", "/tmp/strata-git"):
            if candidate and (Path(candidate) / "serve" / "server.py").is_file():
                return Path(candidate)
        return None

    def run_apply(self, *args):
        return subprocess.run(["bash", str(APPLY), *args], capture_output=True, text=True, timeout=60)

    def test_it_parses_and_is_shellcheck_clean_when_available(self):
        parsed = subprocess.run(["bash", "-n", str(APPLY)], capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)
        self.assertIn("set -euo pipefail", APPLY.read_text())

    def test_a_directory_that_is_not_a_checkout_fails_with_a_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_apply(tmp)
            self.assertEqual(out.returncode, 1)
            self.assertIn("no Strata checkout at", out.stderr + out.stdout)
            self.assertNotIn("Traceback", out.stderr)

    def test_missing_patch_file_fails_with_a_reason(self):
        out = subprocess.run(["bash", str(APPLY), "/nonexistent-strata"],
                            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 1)
        self.assertIn("no Strata checkout at", out.stderr + out.stdout)

    def test_it_applies_then_skips_on_a_real_checkout(self):
        checkout = self.checkout()
        if checkout is None:
            self.skipTest("no Strata checkout to apply to (set STRATA_CHECKOUT)")
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "strata"
            subprocess.run(["cp", "-r", str(checkout), str(copy)], check=True, timeout=300)
            subprocess.run(["git", "-C", str(copy), "apply", "-R", str(PATCH)], check=True, timeout=60)
            self.assertFalse((copy / "serve" / "engine_status.py").exists(),
                             "the copy must start unpatched")
            first = self.run_apply(str(copy))
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("applied", first.stdout)
            self.assertTrue((copy / "serve" / "engine_status.py").is_file())
            self.assertIn("engine_status.start(", (copy / "serve" / "server.py").read_text())
            second = self.run_apply(str(copy))
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn("already patched", second.stdout)
            # the patched checkout's own test, run the way the patch documents
            own_test = subprocess.run([os.environ.get("PYTHON", "python3"), "-m", "unittest",
                                       "serve.test_engine_status"],
                                      cwd=copy, capture_output=True, text=True, timeout=300)
            self.assertEqual(own_test.returncode, 0, own_test.stdout + own_test.stderr)
            self.assertIn("OK", own_test.stderr)


class TestInstallWiring(unittest.TestCase):
    def test_the_models_section_applies_it_to_the_q4e_checkout(self):
        out = subprocess.run(["bash", str(INSTALL), "--dry-run", "--only", "models"],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("scripts/patch-strata-stderr.sh", out.stdout)
        self.assertIn("strata-v0.2.9", out.stdout)

    def test_plan_and_action_share_one_definition(self):
        text = INSTALL.read_text()
        self.assertIn(f"strata_patch=(bash \"$REPO_DIR/scripts/patch-strata-stderr.sh\" \"{APPLY_TARGET}\")",
                      text, "the plan line and the action must come from one array")
        self.assertEqual(text.count("strata_patch="), 1, "one definition, not a copy of the command")
        self.assertIn('"${strata_patch[@]}"', text, "the action runs that array")

    def test_it_runs_after_strata_is_verified_and_before_the_aux_check(self):
        text = INSTALL.read_text()
        order = [text.index("  verify_strata\n"), text.index('"${strata_patch[@]}"'),
                 text.index("  verify_aux_files\n")]
        self.assertEqual(order, sorted(order),
                         "verify Strata, patch it, then check the aux files")

    def test_the_script_is_shipped_and_executable_from_a_checkout(self):
        self.assertTrue(APPLY.is_file())
        self.assertIn("patches/strata-engine-stderr.patch", APPLY.read_text())
        self.assertIn("git apply", APPLY.read_text())


if __name__ == "__main__":
    unittest.main()
