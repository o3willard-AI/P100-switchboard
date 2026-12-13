"""CLI tests — plain-text output, the documented exit codes, and the entry point.

The CLI is driven against a real `ModelManager` with the same injected seams the
manager's own tests use (stop/start patched, health and port/VRAM seams faked),
so the exit-code mapping is exercised against the manager's real error strings
rather than a stub that could drift from them.
"""

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cli
from app import ModelManager, StateStore

REPO = pathlib.Path(__file__).resolve().parent.parent

MODELS = {
    "sysone": {
        "name": "One (systemd)", "kind": "systemd",
        "start": ["systemctl", "--user", "start", "one"],
        "stop": ["systemctl", "--user", "stop", "one"],
        "port": 1234, "health_path": "/health", "load_timeout_s": 30,
        "ctx": "128k", "model": "one",
    },
    "progone": {
        "name": "Two (process group)", "kind": "process-group",
        "start": ["bash", "run.sh"], "cwd": "/tmp",
        "port": 8080, "health_path": "/health", "load_timeout_s": 30,
        "ctx": "768k", "model": "two",
    },
    "quick": {
        "name": "Quick (times out)", "kind": "process-group",
        "start": ["bash", "run.sh"], "cwd": "/tmp",
        "port": 8081, "health_path": "/health", "load_timeout_s": 0.05,
        "ctx": "4k", "model": "quick",
    },
}


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="switchboard-cli-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def manager(self, current=None, health=True, port_free=True, vram=True, models=None):
        store = StateStore(self.root / "state.json")
        state = store.load()
        state["current"] = current
        store.save(state)
        return ModelManager(
            store=store,
            health_check_fn=MagicMock(return_value=health),
            wait_port_free_fn=MagicMock(return_value=port_free),
            wait_vram_idle_fn=MagicMock(return_value=vram),
            poll_interval=0,
            models=models or MODELS,
            state_dir=self.root,
        )

    def run_cli(self, argv, manager=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, manager=manager)
        return code, out.getvalue(), err.getvalue()

    def stop_and_start_ok(self, manager):
        """Never spawn anything: the switch logic is what is under test here."""
        return patch.object(manager, "stop", return_value=True), \
            patch.object(manager, "start", return_value=True)


class TestList(CliTestCase):
    def test_one_plain_line_per_model_with_kind_and_port(self):
        code, out, err = self.run_cli(["list"], self.manager(current="progone"))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(err, "")
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(len(lines), len(MODELS))
        ids = [line.split()[0] for line in lines]
        self.assertEqual(ids, ["sysone", "progone", "quick"])
        by_id = {line.split()[0]: line for line in lines}
        self.assertEqual(by_id["sysone"].split()[-1], "stopped")
        self.assertEqual(by_id["progone"].split()[-1], "running")
        for mid, spec in MODELS.items():
            self.assertIn(("systemd" if spec["kind"] == "systemd" else "process-group"),
                          by_id[mid].split())
            self.assertIn(str(spec["port"]), by_id[mid].split())

    def test_no_colour_codes_anywhere(self):
        for argv in (["list"], ["status"], ["switch", "progone"]):
            manager = self.manager(current="progone")
            stop_p, start_p = self.stop_and_start_ok(manager)
            with stop_p, start_p:
                _, out, err = self.run_cli(argv, manager)
            self.assertNotIn("\x1b[", out + err, argv)

    def test_a_loading_current_model_is_reported_stopped_by_list(self):
        # `list` is the concise binary view; `status` carries the exact state.
        manager = self.manager(current="progone", health=False)
        code, out, _ = self.run_cli(["list"], manager)
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual([ln for ln in out.split("\n") if ln.startswith("progone")][0].split()[-1],
                         "stopped")
        payload = manager.status()
        self.assertEqual(payload["models"]["progone"]["status"], "loading")


class TestStatus(CliTestCase):
    def test_mirrors_the_api_status_payload(self):
        import app as app_module

        manager = self.manager(current="progone")
        with patch.object(app_module, "manager", manager):
            api_payload = app_module.app.test_client().get("/api/status").get_json()
        code, out, _ = self.run_cli(["status"], manager)
        self.assertEqual(code, cli.EXIT_OK)

        lines = out.rstrip("\n").split("\n")
        self.assertEqual(lines[0], f"current: {api_payload['current']}")
        self.assertEqual(lines[1], f"health: {api_payload['health']}")
        # wi-psb-09: the `switching:` line is gone (nothing reads mid-switch
        # state: `switch` blocks), and the connection info is what the operator
        # or an agent needs instead.
        self.assertEqual(
            lines[2],
            f"connect: http://{socket.gethostname()}:8080"
            "/v1/chat/completions (model: two)")
        self.assertNotIn("switching:", out)
        rows = lines[3:]
        self.assertEqual(len(rows), len(api_payload["models"]))
        # Same content by model id. Not positional: the HTTP payload comes back
        # key-sorted by Flask's JSON provider, while the CLI prints registry
        # order.
        self.assertEqual([row.split()[0] for row in rows], list(MODELS))
        for row in rows:
            fields = row.split()
            entry = api_payload["models"][fields[0]]
            self.assertIn(str(entry["port"]), fields)
            self.assertIn(entry["status"], fields)
            self.assertIn(MODELS[fields[0]]["name"], row)

    def test_a_state_file_naming_a_removed_model_does_not_crash(self):
        # models.yaml is data: a model can be renamed (inkling2 -> q4e was) while
        # state.json still names the old id. Report it, do not traceback.
        code, out, err = self.run_cli(["status"], self.manager(current="ghost"))
        self.assertEqual((code, err), (cli.EXIT_OK, ""))
        self.assertEqual(out.split("\n")[0], "current: none")
        self.assertIn("stale_current: ghost", out)
        code, out, _ = self.run_cli(["list"], self.manager(current="ghost"))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual([ln.split()[-1] for ln in out.rstrip("\n").split("\n")],
                         ["stopped"] * len(MODELS))

    def test_idle_box_reports_none(self):
        code, out, _ = self.run_cli(["status"], self.manager(current=None))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(out.split("\n")[0], "current: none")
        self.assertEqual(out.split("\n")[1], "health: none")


class TestSwitch(CliTestCase):
    def test_success_prints_the_resulting_status_and_exits_0(self):
        manager = self.manager(current="sysone")
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            code, out, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual((code, err), (cli.EXIT_OK, ""))
        self.assertEqual(out.split("\n")[0], "current: progone")
        self.assertIn("health: healthy", out)
        self.assertEqual([ln for ln in out.split("\n") if ln.startswith("progone")][0].split()[-1],
                         "running")

    def test_already_current_is_success(self):
        manager = self.manager(current="progone")
        self.assertTrue(manager.switch("progone")["already"])  # the manager's own answer
        code, out, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual((code, err), (cli.EXIT_OK, ""))
        self.assertEqual(out.split("\n")[0], "current: progone")
        self.assertIn("health: healthy", out)

    def test_unknown_model_exits_1(self):
        code, out, err = self.run_cli(["switch", "nope"], self.manager(current="sysone"))
        self.assertEqual(code, cli.EXIT_UNKNOWN)
        self.assertEqual(out, "")
        self.assertIn("unknown model: nope", err)

    def test_port_blocked_exits_2(self):
        manager = self.manager(current="sysone", port_free=False)
        with patch.object(manager, "stop", return_value=True):
            code, out, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        self.assertIn("could not free port", err)

    def test_port_blocked_says_how_to_clear_it(self):
        # switch() stops every OTHER model in registry order, so the port that
        # will not free belongs to the first one it tries. Here that is the
        # process-group model and it has no launch record (a launch from before
        # tracking, or one made by hand) - say so, with the log and procs.json.
        models = {"progone": dict(MODELS["progone"]), "sysone": dict(MODELS["sysone"])}
        manager = self.manager(current="progone", port_free=False, models=models)
        with patch.object(manager, "stop", return_value=True):
            code, _, err = self.run_cli(["switch", "sysone"], manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        self.assertIn("nothing is recorded for it in", err)
        self.assertIn("the next start is recorded", err)
        self.assertIn(f"{self.root}/progone.log", err)  # the manager's real runtime root
        self.assertIn(f"{self.root}/procs.json", err)

    def test_port_blocked_with_a_recorded_group_names_the_pid(self):
        # Same failure, but this switchboard did start it: the hint is about the
        # group it signalled, not about launching it by hand once.
        models = {"progone": dict(MODELS["progone"]), "sysone": dict(MODELS["sysone"])}
        manager = self.manager(current="progone", port_free=False, models=models)
        manager.procs.record("progone", 4242)
        with patch.object(manager, "stop", return_value=True):
            code, _, err = self.run_cli(["switch", "sysone"], manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        self.assertIn("after the process group we recorded for it (pid 4242)", err)
        self.assertNotIn("nothing is recorded", err)

    def test_port_blocked_on_a_systemd_model_points_at_its_unit(self):
        # Registry order decides who is tried first: here the systemd model is
        # not the target, so its port is the one that fails to free.
        models = {"sysone": dict(MODELS["sysone"]), "progone": dict(MODELS["progone"])}
        manager = self.manager(current="sysone", port_free=False, models=models)
        with patch.object(manager, "stop", return_value=True):
            code, _, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        self.assertIn("systemctl --user stop one", err)

    def test_no_hint_for_a_vram_failure(self):
        manager = self.manager(current="sysone", vram=False)
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            _, _, err = self.run_cli(["switch", "progone"], manager)
        self.assertNotIn("hint:", err)

    def test_vram_not_freed_exits_2(self):
        manager = self.manager(current="sysone", vram=False)
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            code, _, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        self.assertIn("VRAM did not free in time", err)

    def test_unhealthy_target_exits_3(self):
        manager = self.manager(current="sysone", health=False)
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            code, _, err = self.run_cli(["switch", "quick"], manager)
        self.assertEqual(code, cli.EXIT_TIMEOUT)
        self.assertIn("did not become healthy in time", err)

    def test_switch_already_in_progress_exits_1(self):
        manager = self.manager(current="sysone")
        manager._switching = {"from": "sysone", "to": "quick"}
        code, _, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_UNKNOWN)
        self.assertIn("switch already in progress", err)


class TestExitCodeMapping(unittest.TestCase):
    """The mapping itself, against the strings the manager really returns."""

    def test_success_variants(self):
        self.assertEqual(cli.exit_code_for({"success": True, "current": "q4e"}), cli.EXIT_OK)
        self.assertEqual(
            cli.exit_code_for({"success": True, "current": "q4e", "already": True}),
            cli.EXIT_OK,
        )

    def test_documented_failure_strings(self):
        cases = {
            "unknown model: q4": cli.EXIT_UNKNOWN,
            "switch already in progress": cli.EXIT_UNKNOWN,
            "could not free port 8080 (q4e still listening — try restarting the app or stopping q4e manually)": cli.EXIT_BUSY,
            "VRAM did not free in time — a previous model is still tearing down": cli.EXIT_BUSY,
            "flashnext did not become healthy in time": cli.EXIT_TIMEOUT,
        }
        for error, expected in cases.items():
            with self.subTest(error=error):
                self.assertEqual(
                    cli.exit_code_for({"success": False, "current": None, "error": error}), expected
                )

    def test_an_unrecognised_failure_is_still_a_failure(self):
        code = cli.exit_code_for({"success": False, "error": "something new broke"})
        self.assertNotEqual(code, cli.EXIT_OK)
        self.assertEqual(code, cli.EXIT_UNKNOWN)
        self.assertNotIn(code, (cli.EXIT_BUSY, cli.EXIT_TIMEOUT))


class TestUsage(CliTestCase):
    def test_no_subcommand_is_a_usage_error(self):
        code, out, err = self.run_cli([])
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertNotEqual(code, cli.EXIT_BUSY)  # a typo must not look like port-busy
        self.assertIn("usage", err.lower())

    def test_unknown_subcommand_is_a_usage_error(self):
        code, _, err = self.run_cli(["swtich"])
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("usage", err.lower())

    def test_switch_without_an_id_is_a_usage_error(self):
        code, _, err = self.run_cli(["switch"])
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("usage", err.lower())

    def test_help_exits_0(self):
        code, out, _ = self.run_cli(["--help"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("switchboard", out)


class TestEntryPoint(CliTestCase):
    """`switchboard` as a shell runs it, against a real registry file."""

    def registry(self):
        path = self.root / "models.yaml"
        path.write_text(
            "paths:\n"
            f'  scream_p100: "{self.root}"\n'
            f'  state_root: "{self.root / "runtime"}"\n'
            "models:\n"
            "  solo:\n"
            '    name: "Solo (test)"\n'
            "    kind: systemd\n"
            '    start: ["systemctl", "--user", "start", "solo"]\n'
            '    stop: ["systemctl", "--user", "stop", "solo"]\n'
            "    port: 9999\n"
            '    health_path: "/health"\n'
            "    load_timeout_s: 30\n"
        )
        return path

    def interpreters(self):
        """The suite's interpreter, plus PATH's python3 when it has the deps.

        `switchboard` runs under `#!/usr/bin/env python3` - on the box that is
        the interpreter the deployed app already runs on. Where the default
        python3 cannot import the app, running it that way is untestable here,
        not a passing case, so it is left out rather than faked.
        """
        found = [sys.executable]
        which = shutil.which("python3")
        if which and which != sys.executable:
            probe = subprocess.run([which, "-c", "import flask, yaml"], capture_output=True)
            if probe.returncode == 0:
                found.append(which)
        return found

    def test_the_wrapper_runs_the_command(self):
        env = dict(os.environ, SWITCHBOARD_CONFIG=str(self.registry()),
                   PYTHONPATH=str(REPO))
        for interpreter in self.interpreters():
            argv = [interpreter, str(REPO / "switchboard"), "list"]
            with self.subTest(argv=argv):
                result = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual(result.returncode, cli.EXIT_OK, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(len(result.stdout.rstrip("\n").split("\n")), 1)
                self.assertIn("solo", result.stdout)
                self.assertIn("9999", result.stdout)
                self.assertNotIn("\x1b[", result.stdout)

    def test_the_wrapper_is_an_executable_script_with_a_python_shebang(self):
        wrapper = REPO / "switchboard"
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertTrue(wrapper.read_text().startswith("#!/usr/bin/env python3"))
        self.assertIn("from cli import main", wrapper.read_text())

    def test_the_wrapper_reports_a_bad_registry_without_a_traceback(self):
        env = dict(os.environ, SWITCHBOARD_CONFIG=str(self.root / "missing.yaml"))
        result = subprocess.run([sys.executable, str(REPO / "switchboard"), "list"],
                                capture_output=True, text=True, env=env, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("switchboard:", result.stderr)

    def test_cli_reuses_the_apps_manager_instead_of_duplicating_it(self):
        source = (REPO / "cli.py").read_text()
        self.assertIn("from app import ModelManager, load_registry", source)
        for duplicated in ("Popen", "killpg", "setsid", "start_new_session"):
            with self.subTest(duplicated=duplicated):
                self.assertNotIn(duplicated, source)


if __name__ == "__main__":
    unittest.main()


class FakeClock:
    """A monotonic clock the test drives, so no test sleeps."""

    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


class TestConnectLine(CliTestCase):
    """`status`, and the tail of a switch, say how to use the current model."""

    def test_status_gives_host_port_and_api_model_name(self):
        code, out, err = self.run_cli(["status"], self.manager(current="progone"))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(err, "")
        self.assertIn(f"connect: http://{socket.gethostname()}:8080"
                      "/v1/chat/completions (model: two)",
                      out.split("\n"))
        self.assertNotIn("switching:", out)

    def test_a_successful_switch_ends_with_the_same_line(self):
        manager = self.manager(current="sysone")
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            code, out, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_OK)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(lines[0], "current: progone")
        self.assertEqual(lines[2], f"connect: http://{socket.gethostname()}:8080"
                                   "/v1/chat/completions (model: two)")
        self.assertNotIn("switching:", out)
        self.assertNotIn("connect:", err)

    def test_connect_is_none_when_the_current_model_is_not_healthy(self):
        # health False -> the current model is "loading", not usable yet.
        code, out, _ = self.run_cli(["status"], self.manager(current="progone", health=False))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("connect: none", out.split("\n"))
        self.assertIn("current: progone", out.split("\n"))

    def test_connect_is_none_when_nothing_is_current(self):
        code, out, _ = self.run_cli(["status"], self.manager(current=None))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("connect: none", out.split("\n"))

    def test_a_stale_current_model_does_not_get_an_endpoint(self):
        manager = self.manager()
        manager.store.save({"current": "gone", "last_switch": None, "history": []})
        code, out, _ = self.run_cli(["status"], manager)
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("connect: none", out.split("\n"))
        self.assertIn("stale_current: gone", out.split("\n"))

    def test_the_endpoint_comes_from_the_payload_the_api_serves(self):
        # The payload IS what /api/status returns, and the CLI mirrors it; a
        # hand-built payload whose port differs from the registry spec must win,
        # or the CLI and the HTTP API could print different endpoints.
        payload = {"current": "progone", "health": "healthy", "models": {
            "progone": {"name": "Two (process group)", "port": 9999, "ctx": "768k",
                        "model": "two", "status": "running"}}}
        models = {"progone": dict(MODELS["progone"])}  # the registry says 8080
        self.assertEqual(
            cli.connect_line(payload, models),
            f"connect: http://{socket.gethostname()}:9999"
            "/v1/chat/completions (model: two)")

    def test_list_stays_the_compact_table(self):
        # The endpoint is for `status`/`switch`: `list` must not grow a line.
        code, out, _ = self.run_cli(["list"], self.manager(current="progone"))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertNotIn("connect:", out)
        self.assertEqual(len(out.rstrip("\n").split("\n")), len(MODELS))


class TestSpinnerUnit(unittest.TestCase):
    """The indicator itself: TTY-only, stdlib only, no sleeping."""

    def test_writes_nothing_when_the_stream_is_not_a_tty(self):
        stream = io.StringIO()  # no isatty -> a pipe
        spin = cli.Spinner("switching to progone", stream=stream)
        for _ in range(5):
            spin.tick(force=True)
        spin.finish()
        self.assertEqual(stream.getvalue(), "")

    def test_a_stream_without_isatty_is_treated_as_a_pipe(self):
        class Bare:
            def __init__(self):
                self.written = []

            def write(self, text):
                self.written.append(text)

        spin = cli.Spinner("switching to progone", stream=Bare())
        spin.tick(force=True)
        spin.finish()
        self.assertEqual(spin.stream.written, [])

    def test_frames_rotate_and_elapsed_is_mm_ss(self):
        clock, stream = FakeClock(), FakeTTY()
        spin = cli.Spinner("switching to q4e", stream=stream, interval=0.5,
                           clock=clock.monotonic)
        # The first frame is drawn at construction: the operator sees it as soon
        # as the load starts, not half a second later.
        self.assertTrue(stream.getvalue().startswith("\r\x1b[K"))
        self.assertIn("switching to q4e", stream.getvalue())
        self.assertIn("00:00", stream.getvalue())
        drawn = [stream.getvalue()]

        clock.advance(0.25)
        self.assertFalse(spin.tick())  # too soon: no redraw
        clock.advance(0.25)
        self.assertTrue(spin.tick())  # 0.5s is due
        drawn.append(stream.getvalue())

        clock.advance(61)
        self.assertTrue(spin.tick())
        drawn.append(stream.getvalue())
        self.assertIn("01:01", stream.getvalue())

        # Frames rotate through the four characters, one line, carriage-returned.
        frames = re.findall(r"\x1b\[K(.) ", stream.getvalue())
        self.assertEqual(frames, ["|", "/", "-"])
        self.assertEqual(stream.getvalue().count("\r"), len(drawn))

    def test_minutes_are_not_capped_at_two_digits(self):
        clock, stream = FakeClock(), FakeTTY()
        spin = cli.Spinner("switching to q4e", stream=stream, clock=clock.monotonic)
        clock.advance(754)
        spin.tick(force=True)
        self.assertIn("12:34", stream.getvalue())

    def test_finish_clears_the_line(self):
        stream = FakeTTY()
        spin = cli.Spinner("switching to q4e", stream=stream)
        spin.tick(force=True)
        spin.finish()
        self.assertTrue(stream.getvalue().endswith("\r\x1b[K"))


class TestSpinnerInTheCli(CliTestCase):
    """A piped run stays one clean record per line; a TTY gets the frames."""

    def test_a_piped_switch_writes_no_frames_or_cursor_control(self):
        manager = self.manager(current="sysone")
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p:
            code, out, err = self.run_cli(["switch", "progone"], manager)
        self.assertEqual(code, cli.EXIT_OK)
        for stream in (out, err):
            self.assertNotIn("\x1b[", stream)
            self.assertNotIn("\r", stream)
            self.assertNotIn("switching to", stream)
        for line in out.rstrip("\n").split("\n"):
            self.assertTrue(line.strip(), repr(line))  # no blank/junk record
        self.assertEqual(err, "")

    def test_the_cli_hands_the_spinner_to_the_managers_waits(self):
        # The waits are where the minutes go, so the CLI attaches its tick to the
        # manager; without that the spinner draws one frame and freezes for the
        # whole load. Counting the ticks proves the wiring, not just the frame.
        manager = self.manager(current="sysone")
        real_switch = manager.switch
        ticks = []

        class RecordingSpinner(cli.Spinner):
            def tick(self, force=False):
                ticks.append(force)
                return super().tick(force=force)

        def fake_switch(target):
            for _ in range(3):
                manager.tick_fn()  # what each poll of the real waits does
            return real_switch(target)

        err, out = FakeTTY(), io.StringIO()
        stop_p, start_p = self.stop_and_start_ok(manager)
        with stop_p, start_p, patch.object(manager, "switch", side_effect=fake_switch), \
                patch.object(cli, "Spinner", RecordingSpinner), \
                patch.object(sys, "stderr", err), contextlib.redirect_stdout(out):
            code = cli.main(["switch", "progone"], manager=manager)
        self.assertEqual(code, cli.EXIT_OK)
        # The construction draw is forced, the poll draws are not. The real
        # switch adds its own health-poll tick on top of the three the fake
        # makes, so the count is "at least the polls".
        self.assertTrue(ticks[0])
        self.assertGreaterEqual(len(ticks), 4)
        self.assertEqual(err.getvalue().count("\x1b[K"), 2)  # one frame, then cleared
        self.assertNotIn("\x1b[", out.getvalue())
        self.assertIn("connect:", out.getvalue())

    def test_a_failed_switch_clears_the_line_before_the_error(self):
        # Error text on stderr must not land on top of a spinner frame.
        manager = self.manager(current="progone", port_free=False)
        stop_p, start_p = self.stop_and_start_ok(manager)
        err = FakeTTY()
        with stop_p, start_p, patch.object(sys, "stderr", err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["switch", "sysone"], manager=manager)
        self.assertEqual(code, cli.EXIT_BUSY)
        value = err.getvalue()
        # The operator saw a frame (the busy path was a real wait), and it was
        # cleared before the error text: a stale spinner line must not sit on top
        # of the message the operator has to read.
        self.assertIn("switching to sysone", value)
        self.assertRegex(value, r"\r\x1b\[K. switching to sysone \.\.\. \d\d:\d\d\r\x1b\[K")
        self.assertIn("could not free port", value)

    def test_list_and_status_never_start_a_spinner(self):
        manager = self.manager(current="progone")
        started = []
        real_spinner = cli.Spinner

        def spy(*args, **kwargs):
            started.append(args)
            return real_spinner(*args, **kwargs)

        with patch.object(cli, "Spinner", side_effect=spy), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            cli.main(["list"], manager=manager)
            cli.main(["status"], manager=manager)
        self.assertEqual(started, [])
