"""wi-psb-07: the contract the engine-32g SSD patch and its applier have to keep.

`build.sh --32g` copies engine/ into build-32g/engine-32g and runs engine-32g/'s
four patch scripts over that copy. Those scripts are lists of find-and-replace
edits, and upstream's refactor of the engine's arena refill loop and arena_set
left two of them pointing at text that is no longer there, so the build stops at
section 3 with "engine-32g/'s patches did not apply to engine/".

These tests pin what the fix has to be, offline:

  * the patch is anchored on the refactored text, and — the point — it does not
    re-state the lines upstream changed inside the loop, so the FNX_ARENA_ALL
    comment and index survive;
  * the text the reps inject is unchanged (one deliberate exception, recorded
    below: the arena_set block binds the pool it now sits in);
  * the applier is idempotent, refuses a diverged checkout with a clear message,
    and needs no Python;
  * install.sh runs it before `build.sh --32g`, and picks the host compiler the
    toolkit accepts.

The applier is driven with a small synthetic patch (the tree it edits is
upstream's, so the real one would need a checkout); `TestRealCheckout` runs the
real patch against a real checkout when one is present, and is skipped, not
failed, without one — the box run is what proves the build itself.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "patches" / "engine-32g-ssd.patch"
APPLIER = ROOT / "scripts" / "patch-engine-32g-ssd.sh"
INSTALL = ROOT / "install.sh"

BASE = "bdb2f60"
PATCHED_FILES = {"engine-32g/ssd_patch.py", "engine-32g/ssd3f_patch.py"}
# The anchors after the refactor (what upstream's code looks like now).
REFILL_ANCHOR = "ck(cudaMemcpy(epd.data(), ec.ep_dn, epd.size() * sizeof(char*), cudaMemcpyDeviceToHost)"
REFILL_LOOP = "for (int k = 0; k < n; ++k) {"
ARENA_CALL = "arena_slots(ec, p, from, to, b.st);"
# What upstream inserted between the loop header and its first line. The patch
# must not touch it.
ARENA_ALL_INDEX = "arena_all_ ? n - 1 - k : k"
# Text the reps inject: byte-for-byte what they injected before.
INJECTED = (
    "std::vector<SsdFill> refill;   // ssd_patch.py: the experts with no host copy, read from the file after the loop",
    "p100_dma_ssd_save(b.dma, keep, b.st);",
    "ssd: the lent slots",
)

SYNTH_PATCH = """synthetic engine-32g patch (the applier's own contract, not upstream's tree)
diff --git a/engine-32g/ssd_patch.py b/engine-32g/ssd_patch.py
--- a/engine-32g/ssd_patch.py
+++ b/engine-32g/ssd_patch.py
@@ -1,3 +1,4 @@
+rep("engine.cu", "old anchor", "new anchor")
 line one
 line two
 line three
"""

SYNTH_FILE = "line one\nline two\nline three\n"


def patch_text():
    return PATCH.read_text()


def added_removed():
    """(added, removed) diff lines, without the +++/--- headers."""
    lines = patch_text().splitlines()
    added = [ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++")]
    removed = [ln[1:] for ln in lines if ln.startswith("-") and not ln.startswith("---")]
    return added, removed


def payload(line):
    """The C++ text a diff line carries, with the Python literal wrapper and indentation off."""
    t = line.strip().replace("\\n", "")
    if t.startswith('"'):
        t = t[1:]
    for _ in range(2):
        t = t.rstrip('")').rstrip(",")
    return t.replace('\\"', '"').strip()


def scripts_touched():
    return set(re.findall(r"^\+\+\+ b/(\S+)", patch_text(), re.M))


def run(cmd, cwd, timeout=120, env=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def checkout_dir():
    d = Path(os.environ.get("SCREAM_DIR", Path.home() / "Scream-P100"))
    if (d / "engine" / "src" / "engine.cu").is_file() and (d / "engine-32g" / "ssd_patch.py").is_file():
        return d
    return None


class TestPatchShape(unittest.TestCase):
    def test_patch_exists_and_names_its_base(self):
        self.assertTrue(PATCH.is_file(), f"missing {PATCH}")
        head = patch_text().split("diff --git")[0]
        self.assertIn(BASE, head, "the patch must say which commit it was made against")

    def test_patch_touches_only_the_two_patch_scripts(self):
        self.assertEqual(scripts_touched(), PATCHED_FILES)
        self.assertNotIn("+++ /dev/null", patch_text(), "the patch deletes files")

    def test_anchor_is_the_refill_loop_not_its_first_line(self):
        """The loop's own table copy is the anchor, so upstream's change inside the loop survives."""
        added, removed = added_removed()
        self.assertTrue(any(REFILL_ANCHOR in ln for ln in added + removed),
                        "the refill anchor must be arena_refill's epd table copy")
        self.assertTrue(any(REFILL_LOOP in payload(ln) for ln in added),
                        "the patch must re-state the loop line it inserts before")
        literals = [ln for ln in added if ln.strip().startswith('"')]   # comments are ours, not the engine's
        self.assertTrue(literals, "the patch adds no literal lines?")
        for line in literals:
            self.assertNotIn(ARENA_ALL_INDEX, line,
                             "the patch re-states upstream's arena_all_ index — that line must be left alone")
            self.assertNotIn("const int i = out[", line,
                             "the patch re-states the loop's index line, which upstream changed")

    def test_arena_set_anchor_carries_the_pool(self):
        """The anchor the patch *writes* is the current call; the one it takes out is the pre-refactor one."""
        added, removed = added_removed()
        self.assertIn(ARENA_CALL, "\n".join(added),
                      "the patch does not write the pool-carrying arena_slots call")
        self.assertNotIn("arena_slots(ec, from, to, b.st);", "\n".join(added),
                         "an added line still carries the pre-refactor call")
        self.assertIn("arena_slots(ec, from, to, b.st);", "\n".join(removed),
                      "the pre-refactor call should be the line the patch removes")

    def test_injected_refill_line_is_not_deleted(self):
        """ssd_patch's injected line is context: it survives the anchor moving."""
        _, removed = added_removed()
        self.assertNotIn("std::vector<SsdFill> refill;", "\n".join(removed),
                         "the patch deletes ssd_patch's injected line")

    def test_nothing_but_the_anchors_changes(self):
        """The lines the patch removes are the anchors and the two lines it deliberately stops touching.

        Everything it takes out comes back: the injected block is re-stated (re-indented, which is why
        this compares payloads), and nothing else is dropped.
        """
        added, removed = added_removed()
        added_payloads = {payload(ln) for ln in added}
        deliberate = {
            "const int i = out[(size_t) k], s = to + k;",     # upstream's loop index: left alone
            "const int p = ec.arena_pool;",                   # the block binds the loop's p now
            "arena_slots(ec, from, to, b.st);",               # the old call, replaced by the pool one
            *[payload(ln) for ln in added if ARENA_CALL in ln],
        }
        dropped = [ln for ln in removed
                   if payload(ln) not in added_payloads and payload(ln) not in deliberate]
        self.assertEqual(dropped, [], "the patch drops lines it does not re-state")

    def test_injected_text_survives(self):
        added, removed = added_removed()
        joined = "\n".join(added) + "\n" + patch_text()
        for needle in INJECTED:
            self.assertIn(needle, joined, f"the patch lost injected text: {needle[:60]}")

    def test_pool_binding_is_the_one_deliberate_change(self):
        """arena_set walks ec.n_pools now; the block binds p instead of declaring ec.arena_pool."""
        added, removed = added_removed()
        self.assertNotIn("const int p = ec.arena_pool;", "\n".join(added),
                         "the block re-declares the pool; it must bind the loop's p")
        self.assertIn("const int p = ec.arena_pool;", "\n".join(removed),
                      "the removed pool local must still be visible on the - side")
        self.assertIn("ec.pool[p]", "\n".join(added), "the block must work on the loop's pool")

    def test_applier_documents_what_it_fixes(self):
        text = APPLIER.read_text()
        for needle in ("ssd_patch.py", "ssd3f_patch.py", "0 matches, want 1", BASE):
            self.assertIn(needle, text, f"the applier's header lost: {needle}")
        self.assertIn("install.sh", text, "the applier should say where it is wired in")


class TestApplier(unittest.TestCase):
    """The three branches and the guard, driven with a synthetic patch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="psb07-applier-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "patches").mkdir()
        shutil.copy(APPLIER, self.repo / "scripts" / APPLIER.name)
        self.patch = self.repo / "patches" / PATCH.name
        self.applier = self.repo / "scripts" / APPLIER.name

    def clean_checkout(self, name="scream"):
        """A checkout holding the pre-patch script, ready for the synthetic patch."""
        d = self.root / name
        (d / "engine-32g").mkdir(parents=True)
        (d / "build.sh").write_text("# build.sh\n")
        (d / "engine-32g" / "ssd_patch.py").write_text(SYNTH_FILE)
        return d

    def test_applies_then_skips(self):
        self.patch.write_text(SYNTH_PATCH)
        d = self.clean_checkout()
        first = run(["bash", str(self.applier), str(d)], self.root)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("applied", first.stdout)
        after = (d / "engine-32g" / "ssd_patch.py").read_text()
        self.assertIn("new anchor", after)
        second = run(["bash", str(self.applier), str(d)], self.root)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("already applied", second.stdout)
        self.assertEqual((d / "engine-32g" / "ssd_patch.py").read_text(), after,
                         "the second run changed the tree")

    def test_diverged_checkout_fails_clearly(self):
        self.patch.write_text(SYNTH_PATCH)
        d = self.clean_checkout()
        (d / "engine-32g" / "ssd_patch.py").write_text("line one\nDIVERGED\nline three\n")
        out = run(["bash", str(self.applier), str(d)], self.root)
        combined = out.stdout + out.stderr
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("diverged", combined)
        self.assertIn("port", combined)
        self.assertNotIn("Traceback", combined)

    def test_missing_checkout_fails_clearly(self):
        self.patch.write_text(SYNTH_PATCH)
        out = run(["bash", str(self.applier), str(self.root / "nope")], self.root)
        combined = out.stdout + out.stderr
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no Scream-P100 checkout", combined)
        self.assertNotIn("Traceback", combined)

    def test_missing_patch_fails_clearly(self):
        out = run(["bash", str(self.applier), str(self.clean_checkout())], self.root)
        combined = out.stdout + out.stderr
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("patch not found", combined)

    def test_applier_needs_no_python(self):
        self.assertNotIn("python", APPLIER.read_text(), "the applier must not need python3")


class TestInstallWiring(unittest.TestCase):
    def test_dry_run_shows_the_patch_before_the_build(self):
        out = run(["bash", str(INSTALL), "--dry-run", "--only", "models"], ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        patch_at = out.stdout.find("patch-engine-32g-ssd.sh")
        build_at = out.stdout.find("build.sh --32g")
        self.assertNotEqual(patch_at, -1, "install.sh never mentions the SSD patch")
        self.assertNotEqual(build_at, -1)
        self.assertLess(patch_at, build_at, "the patch must be planned before the build")

    def test_patch_runs_after_the_checkout_is_confirmed(self):
        """The section checks the checkout is there before touching it."""
        body = INSTALL.read_text().split("sec_models() {", 1)[1].split("\nverify_strata()", 1)[0]
        guard = body.index("no $SCREAM/setup.sh")
        self.assertLess(guard, body.index('"${ssd_patch[@]}"'),
                        "the patch runs before the section knows the checkout exists")

    def test_real_path_runs_the_patch_before_the_build(self):
        """In the section's body, not only in the dry-run plan."""
        body = INSTALL.read_text().split("sec_models() {", 1)[1].split("\nverify_strata()", 1)[0]
        call = body.index('"${ssd_patch[@]}"')
        build = body.index('"${engines_cmd[@]}"')
        self.assertLess(call, build, "the build runs before the patch is applied")
        self.assertIn('scripts/patch-engine-32g-ssd.sh" "$SCREAM"', body,
                      "the patch must be applied to the checkout build.sh reads")

    def test_host_compiler_follows_the_toolkit(self):
        """CUDA 12.0-12.3 refuse g++-13; install.sh must pick by toolkit, not by taste."""
        body = INSTALL.read_text().split("cuda_env_for_engines() {", 1)[1].split("\n}", 1)[0]
        script = (
            "set -uo pipefail\n"
            "have() { command -v \"$1\" >/dev/null 2>&1; }\n"
            "ok() { :; }\nwarn() { echo \"WARN $*\"; }\n"
            "cuda_env_for_engines() {" + body + "\n}\n"
            "cuda_env_for_engines\n"
            "echo \"CUDA=${CUDA:-none} HOSTCXX=${HOSTCXX:-none}\"\n"
        )
        for version, want_cxx in (("12.0", "g++-12"), ("12.3", "g++-12"), ("12.4", "g++-13")):
            with self.subTest(cuda=version):
                root = Path(self._fixture(version))
                stub = root / "stub"
                stub.mkdir()
                for name in ("g++-12", "g++-13"):
                    f = stub / name
                    f.write_text("#!/bin/sh\nexit 0\n")
                    f.chmod(0o755)
                env = dict(os.environ, CUDA_ROOTS=str(root), PATH=f"{stub}:{os.environ['PATH']}")
                out = run(["bash", "-c", script], ROOT, env=env)
                self.assertIn(f"CUDA={root}/cuda-{version}", out.stdout, out.stdout + out.stderr)
                self.assertIn(f"HOSTCXX={want_cxx}", out.stdout,
                              f"CUDA {version} took the wrong host compiler: {out.stdout}")

    def test_host_compiler_warns_when_only_gpp13_is_installed(self):
        body = INSTALL.read_text().split("cuda_env_for_engines() {", 1)[1].split("\n}", 1)[0]
        script = (
            "set -uo pipefail\n"
            "have() { command -v \"$1\" >/dev/null 2>&1; }\n"
            "ok() { :; }\nwarn() { echo \"WARN $*\"; }\n"
            "cuda_env_for_engines() {" + body + "\n}\n"
            "cuda_env_for_engines\n"
        )
        root = Path(self._fixture("12.0"))
        stub = root / "stub"
        stub.mkdir()
        f = stub / "g++-13"
        f.write_text("#!/bin/sh\nexit 0\n")
        f.chmod(0o755)
        env = dict(os.environ, CUDA_ROOTS=str(root), PATH=f"{stub}:{os.environ['PATH']}")
        out = run(["bash", "-c", script], ROOT, env=env)
        self.assertIn("install g++-12", out.stdout, out.stdout + out.stderr)

    def _fixture(self, version):
        d = tempfile.mkdtemp(prefix=f"psb07-cuda{version}-")
        self.addCleanup(shutil.rmtree, d, True)
        (Path(d) / f"cuda-{version}" / "bin").mkdir(parents=True)
        return d


class TestRealCheckout(unittest.TestCase):
    """The real patch, the four scripts, a real checkout: applies, and the pre-patch ones fail.

    Skipped without a checkout (the box run is the real proof); with one it also
    reproduces the brief's failure as a negative control.
    """

    def setUp(self):
        self.scream = checkout_dir()
        if self.scream is None:
            self.skipTest("no Scream-P100 checkout (set SCREAM_DIR)")
        self.tmp = tempfile.TemporaryDirectory(prefix="psb07-e2e-")
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def _run_reps(self, scripts_src):
        """engine/ + scripts in a temp dir, then the four scripts in build.sh's order."""
        tree = self.work / "engine-32g"
        shutil.rmtree(tree, ignore_errors=True)
        shutil.copytree(self.scream / "engine", tree)
        shutil.rmtree(self.work / "scripts", ignore_errors=True)
        shutil.copytree(scripts_src, self.work / "scripts")
        for name in ("ssd_patch", "ssd3_patch", "ssd3f_patch", "ssd3g_patch"):
            out = run(["python3", str(self.work / "scripts" / f"{name}.py")], tree, timeout=300)
            if out.returncode != 0:
                return name, out
        return None, None

    def test_patched_scripts_apply_and_pristine_ones_do_not(self):
        patched = self.scream / "engine-32g"
        if "epd.data(), ec.ep_dn" not in (patched / "ssd_patch.py").read_text():
            self.skipTest("checkout's engine-32g is unpatched (run scripts/patch-engine-32g-ssd.sh)")
        # negative control: the scripts as upstream ships them, reverse-applied out of the patch
        repo = self.work / "rev"
        shutil.copytree(self.scream / "engine-32g", repo / "engine-32g")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "apply", "--reverse", str(PATCH)], cwd=repo, check=True)
        failed, out = self._run_reps(repo / "engine-32g")
        self.assertIsNotNone(failed, "the pre-patch scripts applied: the brief's failure is not reproduced")
        self.assertIn("0 matches, want 1", out.stdout + out.stderr)
        self.assertIn(REFILL_LOOP, out.stdout + out.stderr)
        # and now the patched ones
        failed, out = self._run_reps(patched)
        self.assertIsNone(failed, f"{failed} failed: {out.stdout[-600:]}{out.stderr[-600:]}")
        built = self.work / "engine-32g" / "src"
        self.assertTrue((built / "ssd.hpp").is_file(), "ssd.hpp was not copied in")
        engine_cu = (built / "engine.cu").read_text()
        self.assertIn("std::vector<SsdFill> refill;   // ssd_patch.py", engine_cu)
        self.assertIn("p100_dma_ssd_save(b.dma, keep, b.st);", engine_cu)
        self.assertIn(ARENA_CALL, engine_cu, "the refactored arena_slots call was not preserved")
        self.assertIn(ARENA_ALL_INDEX, engine_cu, "the loop's own index line was overwritten")


if __name__ == "__main__":
    unittest.main()
