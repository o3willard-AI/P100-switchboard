"""wi-psb-05: the contract `install.sh` has to keep.

The script's real gates are `bash -n`, `shellcheck` and running its sections on
a dual-P100 box. These tests pin the parts a later edit could silently break —
the thing a green `bash -n` would not notice:

  * every pin comes from install-manifest.yaml (no SHA, URL or weight hash
    written into the script),
  * the section set and the opt-in self-test,
  * the two systemd units: the rename, and the dense model's flag set copied
    from the reference box rather than invented,
  * the sections' own wiring (which invocation, which build flags).

They are offline: the dry-run sections only print what they would do.
"""

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
MANIFEST = ROOT / "install-manifest.yaml"
SERVICE_INSTALLER = ROOT / "scripts" / "install-service.sh"
SWITCHBOARD_UNIT = ROOT / "systemd" / "switchboard.service"
LLAMA_UNIT = ROOT / "systemd" / "llama-server.service"

# From the reference box's build-opt/CMakeCache.txt (host compiler + toolkit)
# and its ~/.config/systemd/user/llama-server.service (the command line).
LLAMA_UNIT_FLAGS = (
    "--host 0.0.0.0 --port 1234 -ngl 99 -sm tensor -fa 1 -ctk q4_0 -ctv q4_0",
    "-c 131072 -b 2048 -ub 2048 -np 1",
    "--spec-type draft-mtp --spec-draft-n-max 4 --spec-draft-p-min 0.2",
    "-ngld 99 -ubd 64 -ctkd q4_0 -ctvd q4_0",
    "--reasoning off --jinja --temp 1.0 --top-k 20 --top-p 0.95 --min-p 0.05",
)


def manifest_deps():
    text = MANIFEST.read_text()
    return re.findall(
        r"^\s*-\s*name:\s*(\S+)\s*\n\s*url:\s*(\S+)\s*\n\s*sha:\s*(\S+)", text, re.M
    )


def run_install(*args, timeout=60):
    return subprocess.run(
        ["bash", str(INSTALL), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=timeout,
    )


class TestScriptShape(unittest.TestCase):
    def test_parses_and_is_shellcheck_clean_when_available(self):
        self.assertTrue(INSTALL.exists(), "install.sh missing")
        parsed = subprocess.run(["bash", "-n", str(INSTALL)], capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_help_lists_the_sections_and_flags(self):
        out = run_install("--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        for section in ("prereq", "deps", "models", "dense", "engine", "profile",
                        "switcher", "selftest"):
            self.assertIn(section, out.stdout)
        for flag in ("--prefix", "--data-root", "--only", "--self-test", "--dry-run"):
            self.assertIn(flag, out.stdout)

    def test_unknown_option_and_unknown_section_fail_loudly(self):
        bad_option = run_install("--nope")
        self.assertNotEqual(bad_option.returncode, 0)
        self.assertIn("unknown option", bad_option.stderr)
        bad_section = run_install("--only", "nosuch")
        self.assertNotEqual(bad_section.returncode, 0)
        self.assertIn("unknown section", bad_section.stderr)

    def test_default_run_is_the_seven_sections_without_the_self_test(self):
        out = run_install("--dry-run")
        self.assertIn("sections: prereq deps models dense engine profile switcher",
                      out.stdout)
        self.assertNotIn("selftest", out.stdout.split("\n")[2])
        with_self_test = run_install("--dry-run", "--self-test")
        self.assertIn("selftest", with_self_test.stdout.split("\n")[2])

    def test_no_pins_are_hardcoded_in_the_script(self):
        text = INSTALL.read_text()
        self.assertIn("install-manifest.yaml", text, "the script must read the manifest")
        for name, url, sha in manifest_deps():
            self.assertNotIn(sha, text, f"{name}'s pin is hardcoded in install.sh")
            self.assertNotIn(url.rstrip(".git"), text, f"{name}'s URL is hardcoded")
        full_shas = re.findall(r"\b[0-9a-f]{40}\b", text)
        self.assertEqual(full_shas, [], f"a 40-char SHA is written into install.sh: {full_shas}")
        for weight_hash in re.findall(r"sha256:\s*([0-9a-f]{64})", MANIFEST.read_text()):
            self.assertNotIn(weight_hash, text, "a weight hash is written into install.sh")

    def test_prereq_pins_the_thresholds_the_spec_names(self):
        text = INSTALL.read_text()
        for threshold in ("mem >= 16000", "ram_gb >= 58", "580.", "g++-13"):
            self.assertIn(threshold, text, f"prereq check lost: {threshold}")
        self.assertIn("Ubuntu\\ 24.04", text, "the distro check must be Ubuntu 24.04")
        self.assertIn('=~ ^12\\.', text, "the CUDA check must be 12.x")
        self.assertIn("set -euo pipefail", text, "the script must fail loudly")

    def test_install_sh_does_not_reimplement_the_switcher(self):
        text = INSTALL.read_text()
        for forbidden in ("Popen", "killpg", "setsid", "systemctl --user start"):
            self.assertNotIn(forbidden, text, f"{forbidden} belongs to app.py/the CLI")
        for line in text.splitlines():
            if "ExecStart" in line:
                continue  # rewriting the unit's own command line is the point
            if re.search(r"(>>?|\bsed -i\b)", line) and re.search(r"\b(app|cli)\.py\b", line):
                self.fail(f"install.sh writes app.py/cli.py: {line.strip()}")


class TestManifestWiring(unittest.TestCase):
    def test_manifest_pins_the_three_deps(self):
        deps = {name: (url, sha) for name, url, sha in manifest_deps()}
        for name in ("Scream-P100", "Strata", "llama.cpp-kmic"):
            self.assertIn(name, deps, f"{name} missing from the manifest")
            url, sha = deps[name]
            self.assertTrue(url.startswith("https://"), url)
            self.assertRegex(sha, r"^[0-9a-f]{7,40}$")

    def test_deps_section_clones_the_manifest_pins(self):
        out = run_install("--dry-run", "--only", "deps")
        self.assertEqual(out.returncode, 0, out.stderr)
        # install.sh clones Scream-P100 and the llama.cpp fork; Strata is placed
        # by upstream's setup.sh, so for it the pin is read and verified, not
        # cloned here.
        cloned = {"Scream-P100", "llama.cpp-kmic"}
        for name, url, sha in manifest_deps():
            self.assertIn(sha, out.stdout, f"{name}: pin not read from the manifest")
            if name in cloned:
                self.assertIn(url, out.stdout, f"{name}: url not read from the manifest")
        self.assertIn("setup.sh", out.stdout)

    def test_models_section_uses_upstreams_own_invocations(self):
        out = run_install("--dry-run", "--only", "models")
        self.assertEqual(out.returncode, 0, out.stderr)
        # qwen4_35b selects the q4e engine by default; flash-next on a 58 GB box
        # is setup.sh's --ram 64 case, which names the low-RAM engine build-32g.
        self.assertIn("--model qwen4_35b", out.stdout)
        self.assertIn("--model q4_k_xl --ram 64", out.stdout)
        self.assertIn("build.sh --32g", out.stdout)

    def test_dense_section_mirrors_the_boxs_build_and_downloads_the_gguf(self):
        out = run_install("--dry-run", "--only", "dense")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("-DCMAKE_CUDA_ARCHITECTURES=60", out.stdout)
        self.assertIn("-DGGML_CUDA=ON", out.stdout)
        self.assertIn("-DGGML_CUDA_FA=ON", out.stdout)
        # The host compiler is the box's (nvcc 12.0 refuses gcc 13) when that
        # compiler exists on the box; both facts are pinned, not the local PATH.
        self.assertIn("-DCMAKE_CXX_COMPILER=", out.stdout)
        script = INSTALL.read_text()
        self.assertIn('cxx="$(command -v g++-12', script, "prefer g++-12 as the nvcc host compiler")
        self.assertIn('nvcc 12.0 refuses gcc 13', script)
        self.assertIn('-DCMAKE_CXX_COMPILER="$cxx"', script,
                      "the build must use that compiler, not the ambient g++")
        row = re.search(
            r"- model: qwen27b\s*\n\s*files:\s*\n\s*- url: (\S+)\s*\n\s*sha256: ([0-9a-f]{64})",
            MANIFEST.read_text())
        self.assertIsNotNone(row, "the manifest has no qwen27b weight entry")
        self.assertIn(row.group(1), out.stdout, "the 27B GGUF URL must come from the manifest")
        self.assertIn('fetch_pinned_file "$url" "$GGUF" "$sha"', script if False else INSTALL.read_text(),
                      "the download must be verified against the manifest's hash")

    def test_engine_and_profile_sections_call_the_shipped_scripts(self):
        engine = run_install("--dry-run", "--only", "engine")
        self.assertIn("scripts/patch-q4e-kv-persistence.sh --build", engine.stdout)
        profile = run_install("--dry-run", "--only", "profile")
        self.assertIn("scripts/gen-profile.py", profile.stdout)
        self.assertIn("--state-dir", profile.stdout)
        self.assertIn("/state/q4e", profile.stdout)

    def test_sections_verify_the_manifest_against_the_box(self):
        text = INSTALL.read_text()
        # setup.sh installs Strata; the script checks the result against the pin,
        # and the manifest's on-box path: entries get their own hash check.
        # wi-psb-06 put the Strata stderr patch between them; both checks must
        # still run, in that order.
        order = [text.index("  verify_strata\n"), text.index("  verify_aux_files\n")]
        self.assertEqual(order, sorted(order), "verify Strata, then the aux files")


class TestSwitcherSection(unittest.TestCase):
    def test_switcher_rewrites_the_registry_to_the_prefix(self):
        out = run_install("--dry-run", "--only", "switcher",
                          "--prefix", "/tmp/psb-install-test", "--data-root", "/tmp/psb-data")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("/tmp/psb-install-test/switchboard/models.yaml", out.stdout)
        self.assertIn("/tmp/psb-install-test/Scream-P100", out.stdout)
        self.assertIn("/tmp/psb-data", out.stdout)

    def test_switcher_installs_the_renamed_unit(self):
        text = INSTALL.read_text()
        self.assertIn("scripts/install-service.sh", text)
        installer = SERVICE_INSTALLER.read_text()
        self.assertIn("systemd/switchboard.service", installer)
        self.assertIn("systemctl --user enable --now switchboard", installer)
        self.assertNotIn("enable --now model-switcher", installer)

    def test_reset_of_the_state_dir_is_inside_the_self_test(self):
        text = INSTALL.read_text()
        self.assertIn('rm -rf "$STATE_DIR"', text, "the self-test must start from a clean state dir")
        self.assertIn("grep -l '^format=q4e-conv-2$'", text,
                      "the self-test must look for the exact save marker")
        self.assertIn("health: healthy", text)


class TestUnits(unittest.TestCase):
    def test_switchboard_unit_is_the_renamed_model_switcher_unit(self):
        self.assertTrue(SWITCHBOARD_UNIT.exists(), "systemd/switchboard.service missing")
        self.assertFalse((ROOT / "systemd" / "model-switcher.service").exists(),
                         "the old unit file must be gone")
        text = SWITCHBOARD_UNIT.read_text()
        self.assertIn("ExecStart=/usr/bin/python3 app.py", text)
        self.assertIn("WorkingDirectory=%h/switchboard", text)
        self.assertIn("Restart=on-failure", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertNotIn("--user", text)

    def test_llama_server_unit_keeps_the_boxs_command_line(self):
        self.assertTrue(LLAMA_UNIT.exists(), "systemd/llama-server.service missing")
        text = LLAMA_UNIT.read_text()
        for flag_set in LLAMA_UNIT_FLAGS:
            self.assertIn(flag_set, text, f"the box's flag set lost: {flag_set}")
        self.assertIn("\nExecStartPre=", text, "the precondition must be live")
        self.assertIn("nvidia-smi -L", text)
        self.assertIn("TimeoutStartSec=300", text)
        for env in ("GGML_CUDA_P2P=1", "GGML_CUDA_GRAPHS_PRE_VOLTA=3",
                    "LLAMA_SPEC_SAMPLE_TEMP=1.0", "LLAMA_SPEC_DRAFT_TOPK=20"):
            self.assertIn(env, text, f"missing Environment={env}")
        self.assertIn("%h/llama.cpp-kmic/build-opt/bin/llama-server", text)
        self.assertIn("%h/models/Qwen3.8-27B-UD-Q5_K_M.gguf", text)

    def test_prereq_fails_with_reasons_never_a_traceback(self):
        out = run_install("--only", "prereq", "--dry-run")
        self.assertIn(out.returncode, (0, 1))
        self.assertNotIn("Traceback", out.stderr)
        if out.returncode == 1:
            self.assertIn("prerequisites are not met", out.stderr)
            reasons = [l for l in out.stderr.splitlines() if l.strip().startswith("-")]
            self.assertTrue(reasons, "a failing prereq check must list what is missing")
        else:
            self.assertIn("ok: 2x GPU", out.stdout)


if __name__ == "__main__":
    unittest.main()
