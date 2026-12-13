"""Unit tests for ModelManager.switch (mocked subprocess/health layer).

Covers the [DONE]-gate behaviors without a live GPU box:
- stop-then-start ordering (stop current BEFORE start target)
- shared :8080 handling (wait for the port to free after stop)
- health-poll timeout (unhealthy target -> switch reports failure)
- NO pkill string matching (assert the stop path uses killpg)
- setsid usage on start (start_new_session=True)
- systemd branch never spawns a child process for qwen27b
- msw-09: q4e's Q4E_STATE_DIR reaches the child env (and nothing else's), and
  stop() waits the model's declared save grace before escalating to SIGKILL
- psb-01: the registry itself comes from models.yaml (loading, {path}
  resolution, validation, and the clear failure a bad/missing file gets)

Note on the q4e rename: the registry's :8080 model is `q4e` (9e3ccf4 replaced
`inkling2`); these tests still named the old id and were failing on main.
"""

import os
import signal
import subprocess
import sys
import tempfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

from app import ConfigError, ModelManager, MODELS

# The managers below start process-group models, and start() opens that model's
# log under the runtime root (mkdir -p on the way). Point the whole suite at a
# throwaway runtime root so a test run never writes into $HOME.
_RUNTIME = tempfile.TemporaryDirectory(prefix="switchboard-tests-")
RUNTIME = _RUNTIME.name


class TestStaleCurrent(unittest.TestCase):
    """A state file naming a model the registry no longer defines (rename/removal)."""

    def manager(self, stored_current):
        store = MagicMock()
        store.load.return_value = {"current": stored_current, "last_switch": None, "history": []}
        return ModelManager(
            store=store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            models={"only": {"name": "Only", "kind": "process-group", "start": ["bash", "run.sh"],
                             "cwd": "/tmp", "port": 9999, "health_path": "/health",
                             "load_timeout_s": 5, "ctx": "1k", "model": "only"}},
            state_dir=RUNTIME,
        )

    def test_status_reports_it_instead_of_raising(self):
        payload = self.manager("vamoose").status()
        self.assertIsNone(payload["current"])
        self.assertIsNone(payload["health"])
        self.assertEqual(payload["stale_current"], "vamoose")
        self.assertEqual(payload["models"]["only"]["status"], "stopped")

    def test_no_stale_key_when_the_state_agrees_with_the_registry(self):
        self.assertNotIn("stale_current", self.manager("only").status())
        self.assertNotIn("stale_current", self.manager(None).status())

    def test_the_api_reports_it_too(self):
        import app as app_module
        with patch.object(app_module, "manager", self.manager("vamoose")):
            response = app_module.app.test_client().get("/api/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["stale_current"], "vamoose")


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.wait = MagicMock(return_value=0)


class TestSwitchOrdering(unittest.TestCase):
    def setUp(self):
        self.store = MagicMock()
        self.store.load.return_value = {
            "current": "q4e", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )

    def test_stop_current_before_start_target(self):
        calls = []

        def fake_stop(model_id):
            calls.append(("stop", model_id))
            return True

        def fake_start(model_id):
            calls.append(("start", model_id))
            return True

        with patch.object(self.manager, "stop", side_effect=fake_stop), \
             patch.object(self.manager, "start", side_effect=fake_start):
            result = self.manager.switch("flashnext")
        self.assertTrue(result["success"])
        self.assertLess(calls.index(("stop", "q4e")), calls.index(("start", "flashnext")))
        # State saved with the new current model.
        state = self.store.load.return_value
        self.store.save.assert_called_with(
            {**state, "current": "flashnext", "last_switch": unittest.mock.ANY}
        )

    def test_previous_port_waited_free_after_stop(self):
        with patch.object(self.manager, "stop", return_value=True), \
             patch("app.subprocess.Popen", return_value=FakeProc()) as mock_popen, \
             patch("builtins.open"):
            self.manager.switch("flashnext")
        # Every non-target model's port is waited free before starting the
        # target: qwen27b (1234) and q4e (8080), in registry order.
        waited = [c.args[0] for c in self.manager.wait_port_free_fn.call_args_list if c.args]
        self.assertEqual(waited, [1234, 8080])
        # And Popen was used (start ran), without spawning anything real.
        mock_popen.assert_called_once()

    def test_switch_stops_all_non_target_models(self):
        # A model can be running without being tracked (qwen27b auto-starts via
        # systemd on reboot, or was started by hand). switch() must stop EVERY
        # other model, not just the tracked current, or a leftover holds VRAM.
        with patch("app.subprocess.run") as mock_run, \
             patch("app.subprocess.Popen", return_value=FakeProc()), \
             patch("builtins.open"):
            mock_run.return_value = MagicMock(returncode=0)
            result = self.manager.switch("flashnext")  # current=q4e
        self.assertTrue(result["success"])
        # qwen27b (systemd) is stopped even though it is not the "current" model.
        mock_run.assert_any_call(["systemctl", "--user", "stop", "llama-server"],
                                 capture_output=True, text=True)

    def test_health_poll_timeout_reports_failure(self):
        calls = []

        def health(port, path):
            calls.append((port, path))
            return False

        self.manager.health_check_fn = health
        with patch.object(self.manager, "stop", return_value=True), \
             patch("app.subprocess.Popen", return_value=FakeProc()), \
             patch("builtins.open"), \
             patch.object(self.manager, "_wait_healthy", return_value=False) as mock_wait:
            result = self.manager.switch("flashnext")
        mock_wait.assert_called_once()
        self.assertFalse(result["success"])
        self.assertIn("error", result)
        # Consistent failure rule: no state mutation on either failure
        # path, and the occupancy flag is always cleared.
        self.store.save.assert_not_called()
        self.assertEqual(result["current"], "q4e")
        self.assertIsNone(self.manager._switching)

    def test_unknown_model_rejected(self):
        with patch.object(self.manager, "stop") as mock_stop:
            result = self.manager.switch("bogus")
        self.assertFalse(result["success"])
        mock_stop.assert_not_called()

    def test_switch_to_current_is_noop(self):
        with patch.object(self.manager, "stop") as mock_stop, \
             patch.object(self.manager, "start") as mock_start:
            result = self.manager.switch("q4e")
        self.assertTrue(result["success"])
        self.assertTrue(result["already"])
        mock_stop.assert_not_called()
        mock_start.assert_not_called()

    def test_status_reports_ctx_and_switching(self):
        # status() must expose each model's context window + API model name +
        # a switching field, and switching must be None when idle.
        s = self.manager.status()
        self.assertIsNone(s["switching"])
        for mid in MODELS:
            self.assertEqual(s["models"][mid]["ctx"], MODELS[mid]["ctx"])
            self.assertEqual(s["models"][mid]["model"], MODELS[mid]["model"])
        self.assertEqual(s["models"]["qwen27b"]["ctx"], "128k")
        self.assertEqual(s["models"]["q4e"]["ctx"], "768k")
        self.assertEqual(s["models"]["flashnext"]["ctx"], "512k")
        self.assertEqual(s["models"]["qwen27b"]["model"], "Qwen3.8-27B")
        self.assertEqual(s["models"]["q4e"]["model"], "qwen4-35b-a3b-ud-q4_k_xl")
        self.assertEqual(s["models"]["flashnext"]["model"], "qwen3.8-flash-next-ud-q4_k_xl")

    def test_stop_uses_killpg_never_pkill(self):
        self.manager._procs["q4e"] = FakeProc(pid=4242)
        with patch("app.subprocess.run") as mock_run, \
             patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=4242):
            result = self.manager.stop("q4e")
        self.assertTrue(result)
        # killpg(SIGTERM) to the tracked process group, and no pkill/subprocess
        # string matching anywhere in the stop path.
        self.assertTrue(mock_killpg.called)
        self.assertEqual(mock_killpg.call_args[0][1], signal.SIGTERM)
        self.assertEqual(mock_killpg.call_args[0][0], 4242)
        mock_run.assert_not_called()
        # Belt-and-braces: nothing in app.py contains the banned
        # pattern-search tool name (string built by concat so THIS test
        # file doesn't trip its own assertion when grepped).
        import pathlib
        src = pathlib.Path(__file__).parent.parent.joinpath("app.py").read_text()
        self.assertNotIn("pk" + "ill", src)
        self.assertIn("killpg", src)
        self.assertIn("start_new_session=True", src)

    def test_process_group_start_uses_setsid(self):
        with patch("app.subprocess.Popen", return_value=FakeProc()) as mock_popen, \
             patch("builtins.open"):
            self.assertTrue(self.manager.start("flashnext"))
        kwargs = mock_popen.call_args[1]
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
        # env is passed explicitly now (msw-09) but, for a model with no
        # state_dir, it is just the inherited environment -- see
        # TestQ4eStatePersistence for what that env must and must not contain.
        mock_popen.assert_called_once_with(
            MODELS["flashnext"]["start"],
            cwd=MODELS["flashnext"]["cwd"],
            stdout=unittest.mock.ANY,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=unittest.mock.ANY,
        )

    def test_qwen_uses_systemctl_not_child_process(self):
        with patch("app.subprocess.run") as mock_run, \
             patch("app.subprocess.Popen") as mock_popen:
            mock_run.return_value = MagicMock(returncode=0)
            self.assertTrue(self.manager.start("qwen27b"))
            mock_run.assert_called_once_with(
                ["systemctl", "--user", "start", "llama-server"],
                capture_output=True, text=True,
            )
            mock_popen.assert_not_called()

            mock_run.reset_mock()
            self.assertTrue(self.manager.stop("qwen27b"))
            mock_run.assert_called_once_with(
                ["systemctl", "--user", "stop", "llama-server"],
                capture_output=True, text=True,
            )


class TestSwitchingStatesAndGuard(unittest.TestCase):
    """MSW-04: Switching In/Out states + occupancy guard + flag cleanup."""

    def setUp(self):
        self.store = MagicMock()
        self.store.load.return_value = {
            "current": "q4e", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )

    def test_switching_states_during_switch(self):
        # from-model ("Switching Out" even though it is also current),
        # to-model ("Switching In"), third ("stopped").
        with self.manager._lock:
            self.manager._switching = {"from": "q4e", "to": "flashnext"}
        status = self.manager.status()
        self.assertEqual(status["models"]["q4e"]["status"], "Switching Out")
        self.assertEqual(status["models"]["flashnext"]["status"], "Switching In")
        self.assertEqual(status["models"]["qwen27b"]["status"], "stopped")

    def test_port_free_failure_clears_switching_flag(self):
        manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=False),  # port never frees
            poll_interval=0,
            state_dir=RUNTIME,
        )
        with patch.object(manager, "stop", return_value=True):
            result = manager.switch("flashnext")
        self.assertFalse(result["success"])
        self.assertIn("could not free port", result["error"])
        self.assertIsNone(manager._switching)
        # Consistent rule: current preserved, no state write
        self.assertEqual(result["current"], "q4e")

    def test_flag_cleared_when_exception_escapes_try(self):
        manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )
        with patch.object(manager, "stop", return_value=True), \
             patch("app.subprocess.Popen", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                manager.switch("flashnext")
        self.assertIsNone(manager._switching)

    def test_second_switch_rejected_while_first_in_flight(self):
        release = threading.Event()
        entered = threading.Event()

        def blocking_wait_healthy(spec, timeout):
            entered.set()
            release.wait(timeout=5)
            return True

        manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )
        manager._wait_healthy = blocking_wait_healthy

        with patch.object(manager, "stop", return_value=True), \
             patch("app.subprocess.Popen", return_value=FakeProc()), \
             patch("builtins.open"):
            thread = threading.Thread(
                target=lambda: manager.switch("flashnext"), daemon=True,
            )
            thread.start()
            self.assertTrue(entered.wait(timeout=5))

            # Second switch while first is blocked in _wait_healthy
            second = manager.switch("qwen27b")
            self.assertFalse(second["success"])
            self.assertEqual(second["error"], "switch already in progress")

            release.set()
            thread.join(timeout=5)

        # stop/start were called only by the first switch (rejected one
        # must not have touched them — its guard fires before both).
        self.assertIsNone(manager._switching)


class TestLanReachability(unittest.TestCase):
    """MSW-05: every model binds 0.0.0.0 (LAN), distinct ports intact."""

    def test_each_model_binds_all_interfaces(self):
        from app import MODELS
        # flashnext: explicit --host flag
        self.assertIn("0.0.0.0", MODELS["flashnext"]["start"])
        self.assertEqual(
            MODELS["flashnext"]["start"],
            ["bash", "run.sh", "/data/flash-next", "--port", "8081", "--host", "0.0.0.0"],
        )
        # q4e: explicit --host flag (replaced inkling2 in 9e3ccf4)
        self.assertIn("0.0.0.0", MODELS["q4e"]["start"])
        self.assertEqual(
            MODELS["q4e"]["start"],
            ["bash", "run.sh", "/data/qwen4-35b-q4e", "--port", "8080", "--host", "0.0.0.0"],
        )
        # qwen27b: systemd unit (externally configured --host 0.0.0.0);
        # its registry start is the systemctl call, unchanged.
        self.assertEqual(
            MODELS["qwen27b"]["start"],
            ["systemctl", "--user", "start", "llama-server"],
        )

    def test_distinct_ports_preserved(self):
        from app import MODELS
        ports = [spec["port"] for spec in MODELS.values()]
        self.assertEqual(len(set(ports)), 3)  # no collisions
        self.assertEqual(MODELS["qwen27b"]["port"], 1234)
        self.assertEqual(MODELS["q4e"]["port"], 8080)
        self.assertEqual(MODELS["flashnext"]["port"], 8081)


class TestPersistentServiceUnit(unittest.TestCase):
    """MSW-07: the persistent user unit file exists with the required
    directives (no auto-start of any model; /usr/bin/python3 only)."""

    def test_unit_file_exists_with_required_directives(self):
        from pathlib import Path
        unit = Path(__file__).parent.parent / "systemd" / "switchboard.service"
        self.assertTrue(unit.exists(), "systemd/switchboard.service missing")
        text = unit.read_text()
        for directive in (
            "ExecStart=/usr/bin/python3 app.py",
            "WorkingDirectory=%h/switchboard",
            "Restart=on-failure",
            "WantedBy=default.target",
        ):
            self.assertIn(directive, text, f"directive missing: {directive}")

    def test_unit_does_not_autostart_models_or_use_user_flag(self):
        from pathlib import Path
        text = (Path(__file__).parent.parent / "systemd"
                / "switchboard.service").read_text()
        # No --user flag (it IS a user unit) and no model-start hook.
        self.assertNotIn("--user", text)
        self.assertNotIn("ExecStartPre", text)


class TestVramIdleWait(unittest.TestCase):
    """MSW-08: switch waits for VRAM idle before start; _wait_vram_idle
    semantics (idle / busy-timeout / probe-failure => True)."""

    def setUp(self):
        self.store = MagicMock()
        self.store.load.return_value = {
            "current": "flashnext", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )

    def test_switch_waits_vram_idle_between_stop_and_start(self):
        order = []
        real_vram = MagicMock(return_value=True)

        def stop_rec(m): order.append("stop"); return True
        def start_rec(m): order.append("start"); return True
        def vram_rec(): order.append("vram"); return real_vram()

        with patch.object(self.manager, "stop", side_effect=stop_rec), \
             patch.object(self.manager, "start", side_effect=start_rec), \
             patch.object(self.manager, "wait_vram_idle_fn", side_effect=vram_rec):
            result = self.manager.switch("q4e")
        self.assertTrue(result["success"])
        self.assertLess(order.index("stop"), order.index("vram"))
        self.assertLess(order.index("vram"), order.index("start"))

    def test_vram_not_idle_blocks_switch_and_keeps_current(self):
        with patch.object(self.manager, "stop", return_value=True) as mock_stop, \
             patch.object(self.manager, "start", return_value=True) as mock_start, \
             patch.object(self.manager, "wait_vram_idle_fn", return_value=False):
            result = self.manager.switch("q4e")
        self.assertFalse(result["success"])
        self.assertIn("VRAM did not free in time", result["error"])
        self.assertEqual(result["current"], "flashnext")  # unchanged
        mock_stop.assert_called()
        mock_start.assert_not_called()

    def test_wait_vram_idle_true_when_all_below_threshold(self):
        ok = subprocess.CompletedProcess([], 0, stdout="120\n88\n")
        manager = ModelManager(poll_interval=0)
        with patch("app.subprocess.run", return_value=ok):
            self.assertTrue(manager._wait_vram_idle(timeout=5, threshold_mib=512))

    def test_wait_vram_idle_false_on_timeout_when_busy(self):
        busy = subprocess.CompletedProcess([], 0, stdout="7000\n12\n")
        manager = ModelManager(poll_interval=0)
        with patch("app.subprocess.run", return_value=busy):
            self.assertFalse(manager._wait_vram_idle(timeout=0, threshold_mib=512))

    def test_wait_vram_idle_true_when_probe_fails(self):
        manager = ModelManager(poll_interval=0)
        with patch("app.subprocess.run", side_effect=OSError("no nvidia-smi")):
            self.assertTrue(manager._wait_vram_idle(timeout=5))
        failed = subprocess.CompletedProcess([], 1, stdout="")
        with patch("app.subprocess.run", return_value=failed):
            self.assertTrue(manager._wait_vram_idle(timeout=5))
        junk = subprocess.CompletedProcess([], 0, stdout="not-a-number\n")
        with patch("app.subprocess.run", return_value=junk):
            self.assertTrue(manager._wait_vram_idle(timeout=5))


class TestQ4eStatePersistence(unittest.TestCase):
    """msw-09: q4e keeps its conversations across a model switch.

    The engine does both halves of the work — its SIGTERM handler writes the
    conversations into Q4E_STATE_DIR, and the next start reads the same
    variable back — so this side has exactly two responsibilities: put that
    variable in the q4e CHILD's environment, and leave the engine enough time
    to finish writing before the SIGKILL.
    """

    def setUp(self):
        self.store = MagicMock()
        self.store.load.return_value = {
            "current": "flashnext", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )

    # ── the registry ───────────────────────────────────

    def test_q4e_declares_the_state_dir_and_save_grace(self):
        from app import STATE_DIR
        self.assertEqual(
            MODELS["q4e"]["state_dir"],
            str(Path.home() / ".switchboard" / "state" / "q4e"),
        )
        # Same root the app already uses for state.json, so the engine's saved
        # conversations land beside it instead of a second, stray directory.
        self.assertEqual(MODELS["q4e"]["state_dir"], str(STATE_DIR / "state" / "q4e"))
        self.assertEqual(MODELS["q4e"]["stop_grace_s"], 30)

    def test_only_q4e_declares_persistence(self):
        # Only the q4e engine saves; the other two keep the original shape
        # (no state_dir -> no Q4E_STATE_DIR, no grace -> the 5s default).
        for mid in ("qwen27b", "flashnext"):
            self.assertNotIn("state_dir", MODELS[mid], mid)
            self.assertNotIn("stop_grace_s", MODELS[mid], mid)

    # ── start(): the child's environment ───────────────

    def test_start_sets_q4e_state_dir_in_the_child_env(self):
        """The engine sees Q4E_STATE_DIR; everything else is the real env.

        Mutation check: drop the `state_dir` branch -> KeyError below; drop
        `env=env` from Popen -> Popen sees env=None and this fails.
        """
        with patch("app.subprocess.Popen", return_value=FakeProc()) as mock_popen, \
             patch("builtins.open"):
            self.assertTrue(self.manager.start("q4e"))
        env = mock_popen.call_args[1]["env"]
        self.assertEqual(env["Q4E_STATE_DIR"], MODELS["q4e"]["state_dir"])
        # The rest of the environment is inherited unchanged (the engine still
        # needs PATH, CUDA_VISIBLE_DEVICES, its Q4E_* tuning knobs, ...).
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
        self.assertTrue(env.get("HOME"))

    def test_start_does_not_mutate_our_own_environment(self):
        """Only the child's copy is touched — never os.environ itself.

        Mutation check: set os.environ["Q4E_STATE_DIR"] instead of the copy ->
        this fails, and the app's own process (and any model started later)
        would inherit q4e's state dir.
        """
        before = dict(os.environ)
        with patch("app.subprocess.Popen", return_value=FakeProc()), \
             patch("builtins.open"):
            self.manager.start("q4e")
        self.assertNotIn("Q4E_STATE_DIR", os.environ)
        self.assertEqual(dict(os.environ), before)

    def test_model_without_state_dir_gets_an_unmodified_env(self):
        """Backward compatibility: flashnext behaves exactly as before.

        Mutation check: assign env["Q4E_STATE_DIR"] unconditionally (e.g.
        `spec.get("state_dir", "")`) -> the variable is present-but-empty and
        this fails, which is the bug that would also break a model whose
        engine reads that variable for something else.
        """
        with patch("app.subprocess.Popen", return_value=FakeProc()) as mock_popen, \
             patch("builtins.open"):
            self.assertTrue(self.manager.start("flashnext"))
        env = mock_popen.call_args[1]["env"]
        self.assertNotIn("Q4E_STATE_DIR", env)
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
        self.assertIsNot(env, os.environ)  # a copy, never the process env itself

    # ── stop(): the save grace ─────────────────────────

    def test_stop_gives_q4e_its_save_grace_then_still_kills_at_5s(self):
        """SIGTERM gets the model's grace; SIGKILL keeps the original 5s.

        Mutation check: hardcode the grace back to 5 -> timeouts become
        [5, 5]; use the model's grace for the SIGKILL wait too -> [30, 30].
        Either way the list below fails, because the two waits are asserted
        together — the point is that the LONG wait applies only to the
        graceful signal.
        """
        proc = FakeProc(pid=4242)
        proc.wait = MagicMock(side_effect=[subprocess.TimeoutExpired("q4e", 30), 0])
        self.manager._procs["q4e"] = proc
        with patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=4242):
            self.assertTrue(self.manager.stop("q4e"))
        self.assertEqual(
            [c.args[1] for c in mock_killpg.call_args_list],
            [signal.SIGTERM, signal.SIGKILL],
        )
        self.assertEqual([c.kwargs["timeout"] for c in proc.wait.call_args_list], [30, 5])

    def test_stop_returns_after_the_graceful_signal_when_the_engine_exits(self):
        """The common case: the engine saves and exits well inside the grace."""
        proc = FakeProc(pid=4242)  # wait() returns 0 immediately
        self.manager._procs["q4e"] = proc
        with patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=4242):
            self.assertTrue(self.manager.stop("q4e"))
        self.assertEqual(len(mock_killpg.call_args_list), 1)  # no SIGKILL needed
        self.assertEqual(mock_killpg.call_args_list[0].args[1], signal.SIGTERM)
        self.assertEqual(proc.wait.call_args.kwargs["timeout"], 30)

    def test_stop_keeps_the_5s_default_for_a_model_without_a_grace(self):
        proc = FakeProc(pid=4242)
        self.manager._procs["flashnext"] = proc
        with patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=4242):
            self.assertTrue(self.manager.stop("flashnext"))
        self.assertEqual(proc.wait.call_args.kwargs["timeout"], 5)

    # ── the wiring: switch() must reach that grace ─────

    def test_switch_away_from_q4e_waits_the_save_grace_before_sigkill(self):
        """switch() -> stop() -> the 30s grace, over the real code path.

        stop() honouring the grace proves nothing about a switch: the engine
        is only ever stopped through switch(). Deleting the per-model grace
        from the loop (or stopping q4e somewhere that bypasses stop()) is what
        this catches — a switch would then SIGKILL the engine 5s into writing
        a 768k-context save.
        """
        proc = FakeProc(pid=5150)
        proc.wait = MagicMock(side_effect=[subprocess.TimeoutExpired("q4e", 30), 0])
        store = MagicMock()
        store.load.return_value = {"current": "q4e", "last_switch": None, "history": []}
        manager = ModelManager(
            store=store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
            state_dir=RUNTIME,
        )
        manager._procs["q4e"] = proc
        with patch("app.subprocess.run", return_value=MagicMock(returncode=0)), \
             patch("app.subprocess.Popen", return_value=FakeProc()), \
             patch("builtins.open"), \
             patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=5150):
            result = manager.switch("flashnext")
        self.assertTrue(result["success"])
        self.assertEqual(
            [c.args[1] for c in mock_killpg.call_args_list],
            [signal.SIGTERM, signal.SIGKILL],
        )
        self.assertEqual(
            [c.kwargs["timeout"] for c in proc.wait.call_args_list], [30, 5],
        )
        self.assertEqual(result["current"], "flashnext")


class TestConfigRegistry(unittest.TestCase):
    """psb-01: the model registry is data (models.yaml), not code.

    The gate is "a fresh box defines its own models without touching code", so
    these tests do not only load the shipped file: they load *other* files, and
    check that the app follows them — and refuses the broken ones by name.
    """

    def setUp(self):
        from app import load_config
        self.load_config = load_config
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, config, name="models.yaml"):
        """Write a config dict as YAML (dicts keep the cases readable)."""
        path = self.root / name
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        return path

    def good(self, **model_overrides):
        """A two-model registry: one systemd, one process-group engine."""
        engine = {
            "name": "Engine (test)", "kind": "process-group",
            "start": ["bash", "run.sh", "{data_root}/engine", "--port", "7002", "--host", "0.0.0.0"],
            "stop": None, "port": 7002, "load_timeout_s": 60,
            "state_dir": str(self.root / "state" / "engine"),
        }
        engine.update(model_overrides)
        return self.write({
            "paths": {"scream_p100": str(self.root / "Scream-P100"),
                      "data_root": str(self.root / "data")},
            "models": {
                "mini": {"name": "Mini (test)", "kind": "systemd",
                         "start": ["systemctl", "--user", "start", "mini"],
                         "stop": ["systemctl", "--user", "stop", "mini"],
                         "port": 7001, "load_timeout_s": 30},
                # a process-group model with no persistence: it must be started
                # by this app, with the plain inherited environment.
                "plain": {"name": "Plain (test)", "kind": "process-group",
                          "start": ["bash", "run.sh", "{data_root}/plain", "--port", "7003"],
                          "stop": None, "port": 7003, "load_timeout_s": 60},
                "engine": engine,
            },
        })

    def manager_for(self, cfg, current=None):
        store = MagicMock()
        store.load.return_value = {"current": current, "last_switch": None, "history": []}
        return ModelManager(store=store, models=cfg["models"], state_dir=self.root / "runtime",
                            health_check_fn=MagicMock(return_value=True),
                            wait_port_free_fn=MagicMock(return_value=True),
                            poll_interval=0,
                            wait_vram_idle_fn=MagicMock(return_value=True))

    # ── resolution ─────────────────────────────────────

    def test_paths_resolve_and_placeholders_are_substituted(self):
        cfg = self.load_config(self.good())
        self.assertEqual(cfg["paths"]["data_root"], str(self.root / "data"))
        engine = cfg["models"]["engine"]
        self.assertEqual(engine["start"][2], str(self.root / "data" / "engine"))
        self.assertNotIn("{data_root}", " ".join(engine["start"]))
        # run.sh is relative: the working directory is where the checkout is.
        self.assertEqual(engine["cwd"], str(self.root / "Scream-P100"))
        self.assertEqual(engine["state_dir"], str(self.root / "state" / "engine"))

    def test_explicit_cwd_wins_over_the_default(self):
        cfg = self.load_config(self.good(cwd="{data_root}/engine-checkout"))
        self.assertEqual(cfg["models"]["engine"]["cwd"], str(self.root / "data" / "engine-checkout"))

    def test_shipped_registry_matches_the_shipped_yaml(self):
        """The file is the source of truth: nothing drifted into a literal."""
        raw = yaml.safe_load((Path(__file__).parent.parent / "models.yaml").read_text())
        self.assertEqual(sorted(raw["models"]), sorted(MODELS))
        for mid, spec in raw["models"].items():
            self.assertEqual(MODELS[mid]["kind"], spec["kind"], mid)
            self.assertEqual(MODELS[mid]["port"], spec["port"], mid)
            self.assertEqual(MODELS[mid]["name"], spec["name"], mid)
            self.assertEqual(MODELS[mid]["load_timeout_s"], spec["load_timeout_s"], mid)
            for arg in MODELS[mid]["start"]:
                self.assertNotIn("{", arg, f"{mid}: unresolved placeholder in {arg!r}")

    def test_shipped_values_are_the_documented_ones(self):
        cfg = self.load_config(Path(__file__).parent.parent / "models.yaml")
        self.assertEqual(cfg["paths"]["data_root"], "/data")
        self.assertEqual(cfg["models"]["q4e"]["start"],
                         ["bash", "run.sh", "/data/qwen4-35b-q4e", "--port", "8080", "--host", "0.0.0.0"])
        self.assertEqual(cfg["models"]["q4e"]["state_dir"],
                         str(Path.home() / ".switchboard" / "state" / "q4e"))
        self.assertEqual(cfg["models"]["q4e"]["stop_grace_s"], 30)
        self.assertEqual(cfg["models"]["flashnext"]["start"],
                         ["bash", "run.sh", "/data/flash-next", "--port", "8081", "--host", "0.0.0.0"])
        self.assertEqual(cfg["models"]["flashnext"]["cwd"], str(Path.home() / "Scream-P100"))
        # A model with no state_dir and no grace keeps the original defaults.
        self.assertNotIn("state_dir", cfg["models"]["flashnext"])
        self.assertNotIn("stop_grace_s", cfg["models"]["flashnext"])

    # ── the manager follows the file, not a hardcoded dict ──

    def test_manager_runs_from_an_injected_registry(self):
        """A model that exists only in a YAML file can be switched to.

        Mutation check: put the registry back as a module-level literal and
        read that in the methods -> "mini" is unknown here.
        """
        cfg = self.load_config(self.good())
        manager = self.manager_for(cfg)
        with patch("app.subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
            result = manager.switch("mini")
        self.assertTrue(result["success"])
        self.assertEqual(result["current"], "mini")
        mock_run.assert_any_call(["systemctl", "--user", "start", "mini"],
                                 capture_output=True, text=True)
        self.assertNotIn("mini", MODELS)  # the shipped box's registry, untouched

    def test_injected_registry_decides_the_save_grace(self):
        """No grace in the file -> the 5s default, taken from *this* config.

        Mutation check: read the grace from the shipped MODELS dict instead of
        the injected registry -> this engine (no grace) would get q4e's 30s.
        """
        cfg = self.load_config(self.good())
        manager = self.manager_for(cfg)
        proc = FakeProc(pid=4242)
        manager._procs["engine"] = proc
        with patch("os.killpg") as mock_killpg, patch("os.getpgid", return_value=4242):
            self.assertTrue(manager.stop("engine"))
        self.assertEqual(proc.wait.call_args.kwargs["timeout"], 5)
        self.assertEqual([c.args[1] for c in mock_killpg.call_args_list], [signal.SIGTERM])

    def test_injected_registry_decides_the_state_dir_env(self):
        cfg = self.load_config(self.good())
        manager = self.manager_for(cfg)
        with patch("app.subprocess.run", return_value=MagicMock(returncode=0)) as mock_run, \
             patch("app.subprocess.Popen", return_value=FakeProc()) as mock_popen, \
             patch("builtins.open"):
            manager.start("engine")   # declares a state_dir
            manager.start("plain")    # does not
            manager.start("mini")     # systemd: never a child process
        engine_call, plain_call = mock_popen.call_args_list
        self.assertEqual(engine_call[1]["env"]["Q4E_STATE_DIR"], str(self.root / "state" / "engine"))
        self.assertNotIn("Q4E_STATE_DIR", plain_call[1]["env"])   # no leak into a sibling
        self.assertIsNot(plain_call[1]["env"], os.environ)        # a copy, never the process env
        # Both process-group models run where run.sh lives; the systemd one
        # never becomes a child process.
        self.assertEqual(engine_call[1]["cwd"], str(self.root / "Scream-P100"))
        self.assertEqual(plain_call[1]["cwd"], str(self.root / "Scream-P100"))
        mock_run.assert_any_call(["systemctl", "--user", "start", "mini"],
                                 capture_output=True, text=True)
        self.assertEqual(mock_popen.call_count, 2)

    def test_log_path_follows_the_runtime_root(self):
        manager = ModelManager(state_dir=self.root / "runtime", poll_interval=0)
        self.assertEqual(manager._log_path("q4e"), self.root / "runtime" / "q4e.log")

    def test_runtime_root_is_the_generalized_name(self):
        from app import STATE_DIR, STATE_FILE
        # item 4: the repo's runtime name, not the deployed box's
        # ~/.model-switcher (which this task must not touch).
        self.assertEqual(STATE_DIR, Path.home() / ".switchboard")
        self.assertEqual(STATE_FILE, STATE_DIR / "state.json")
        self.assertNotIn(".model-switcher", Path(__file__).parent.parent.joinpath("app.py").read_text())

    # ── a registry that cannot be trusted fails by name ──

    def base_model(self):
        return {"name": "B", "kind": "process-group", "start": ["bash", "run.sh", "/x"],
                "stop": None, "port": 7003, "load_timeout_s": 60}

    def single(self, spec):
        """One (deliberately broken) model, with the paths it needs to get far
        enough to fail on its own key rather than on a missing path."""
        return self.write({"paths": {"scream_p100": str(self.root / "Scream-P100"),
                                     "data_root": str(self.root / "data")},
                           "models": {"broken": spec}})

    def test_missing_file_is_named_in_the_error(self):
        missing = self.root / "nope.yaml"
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(missing)
        self.assertIn(str(missing), str(ctx.exception))
        self.assertIn("SWITCHBOARD_CONFIG", str(ctx.exception))

    def test_bad_yaml_reports_the_parser_reason(self):
        path = self.root / "broken.yaml"
        path.write_text("models: [unclosed\n  bad: : :\n")
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("not valid YAML", str(ctx.exception))

    def test_empty_file_is_rejected(self):
        path = self.root / "empty.yaml"
        path.write_text("")
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("empty", str(ctx.exception))

    def test_no_models_is_rejected(self):
        path = self.write({"paths": {"data_root": "/data"}})
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("'models'", str(ctx.exception))

    def test_single_model_errors(self):
        """Each bad registry names its own key — the point of validating."""
        cases = []
        m = self.base_model(); m["stop_grace"] = 30            # a typo'd key
        cases.append(("unknown key", m, "unknown key"))
        m = self.base_model(); m["kind"] = "docker"
        cases.append(("bad kind", m, "kind"))
        m = self.base_model(); m["port"] = 99999
        cases.append(("bad port", m, "1-65535"))
        m = self.base_model(); m["start"] = []
        cases.append(("empty start", m, "non-empty argv"))
        m = self.base_model(); m["load_timeout_s"] = 0
        cases.append(("zero timeout", m, ">= 1"))
        m = self.base_model(); m["start"] = ["bash", "{nope}/run.sh"]   # a typo'd path
        cases.append(("unknown placeholder", m, "unknown path placeholder"))
        m = self.base_model(); del m["name"]
        cases.append(("missing required key", m, "missing required key"))
        for label, spec, expected in cases:
            with self.subTest(label):
                path = self.single(spec)
                with self.assertRaises(ConfigError) as ctx:
                    self.load_config(path)
                self.assertIn(expected, str(ctx.exception), label)

    def test_duplicate_ports_are_rejected(self):
        # Two models on one port would answer each other's requests; the
        # distinct-port invariant the README documents is enforced here.
        a = self.base_model(); a["name"] = "A"
        b = self.base_model(); b["name"] = "B"
        path = self.write({"paths": {"scream_p100": str(self.root / "Scream-P100")},
                           "models": {"a": a, "b": b}})  # both on 7003
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("already used", str(ctx.exception))

    def test_state_dir_on_a_systemd_model_is_rejected(self):
        # A systemd unit has no child environment: accepting this would promise
        # persistence the model can never get.
        path = self.write({"models": {"s": {
            "name": "S", "kind": "systemd",
            "start": ["systemctl", "--user", "start", "s"],
            "stop": ["systemctl", "--user", "stop", "s"],
            "port": 7004, "load_timeout_s": 10, "state_dir": "/tmp/x"}}})
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("process-group", str(ctx.exception))

    def test_systemd_model_without_a_stop_argv_is_rejected(self):
        path = self.write({"models": {"s": {
            "name": "S", "kind": "systemd",
            "start": ["systemctl", "--user", "start", "s"],
            "port": 7004, "load_timeout_s": 10}}})
        with self.assertRaises(ConfigError) as ctx:
            self.load_config(path)
        self.assertIn("'stop' argv", str(ctx.exception))

    # ── the app itself fails cleanly, not with a traceback ──

    def test_running_the_app_without_a_registry_exits_clearly(self):
        app_py = Path(__file__).parent.parent / "app.py"
        absent = self.root / "absent.yaml"
        env = dict(os.environ, SWITCHBOARD_CONFIG=str(absent))
        proc = subprocess.run([sys.executable, str(app_py)], env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("switchboard:", proc.stderr)
        self.assertIn(str(absent), proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_app_source_has_no_hardcoded_registry_or_paths(self):
        src = Path(__file__).parent.parent.joinpath("app.py").read_text()
        # items 2/3: no dict literal carrying the models, and no absolute model
        # path baked into the code — those live in models.yaml.
        self.assertNotIn("MODELS = {", src)
        self.assertNotIn("/data/", src)
        self.assertNotIn("Scream-P100", src)
        self.assertIn("load_config", src)


if __name__ == "__main__":
    unittest.main()


class TestTickSeam(unittest.TestCase):
    """wi-psb-09: every blocking wait calls tick_fn once per poll.

    The waits are where a load's minutes go, so a progress indicator hangs off
    them; if a wait stopped ticking, `switchboard switch` would show one frozen
    frame for the whole load.
    """

    def manager(self, **kwargs):
        kwargs.setdefault("poll_interval", 0)
        return ModelManager(store=MagicMock(), state_dir=RUNTIME, **kwargs)

    def test_the_health_poll_ticks_on_every_iteration(self):
        ticks = []
        health = MagicMock(side_effect=[False, False, False, True])
        manager = self.manager(health_check_fn=health,
                               tick_fn=lambda: ticks.append(1))
        spec = {"port": 9999, "health_path": "/health"}
        self.assertTrue(manager._wait_healthy(spec, timeout=5))
        self.assertEqual(health.call_count, 4)  # 3 unhealthy polls, then ready
        self.assertEqual(len(ticks), 3)         # one tick per poll that pauses

    def test_the_health_poll_ticks_through_the_whole_load(self):
        # 2-5 minutes of load = many unhealthy polls; a tick per poll is what
        # keeps the spinner moving for all of them.
        ticks = []
        health = MagicMock(side_effect=[False] * 12 + [True])
        manager = self.manager(health_check_fn=health,
                               tick_fn=lambda: ticks.append(1))
        self.assertTrue(manager._wait_healthy({"port": 9999, "health_path": "/health"},
                                              timeout=60))
        self.assertEqual(len(ticks), 12)  # every poll of the load, not just the first

    def test_the_port_free_wait_ticks(self):
        ticks = []
        manager = self.manager(tick_fn=lambda: ticks.append(1))
        with patch.object(manager, "_raw_port_free", side_effect=[False, False, True]):
            self.assertTrue(manager._wait_for_port_free(8080, timeout=5))
        self.assertEqual(len(ticks), 2)  # polls that found it held, not the free one

    def test_the_group_gone_wait_ticks(self):
        ticks = []
        manager = self.manager(tick_fn=lambda: ticks.append(1))
        with patch("app.os.killpg"), patch("app.pgid_live_members",
                                           side_effect=[{1}, {1}, set()]):
            self.assertEqual(manager._wait_pg_gone(1234, timeout=5), 0)
        # It ticks on the way through the wait (twice per 0.2s pause: at the
        # start of the slice and when the pause ends), not once for the lot.
        self.assertGreaterEqual(len(ticks), 2)

    def test_the_vram_wait_ticks(self):
        ticks = []
        manager = self.manager(tick_fn=lambda: ticks.append(1))
        busy = MagicMock(returncode=0, stdout="9000\n9000\n")
        idle = MagicMock(returncode=0, stdout="10\n10\n")
        with patch("app.subprocess.run", side_effect=[busy, busy, idle]):
            self.assertTrue(manager._wait_vram_idle(timeout=5))
        self.assertEqual(len(ticks), 2)

    def test_a_manager_without_a_tick_fn_is_fine(self):
        # The web app and every older test construct managers with no tick.
        manager = self.manager()
        manager._wait_healthy({"port": 9999, "health_path": "/health"}, timeout=0)
        manager.tick_fn()

    def test_the_pause_ticks_every_half_second_of_a_two_second_poll(self):
        # Measured on the box: ticking once per 2s poll LOOKS frozen. The probes
        # stay at poll_interval; the indicator must not.
        ticks, sleeps = [], []
        manager = self.manager(poll_interval=2, tick_fn=lambda: ticks.append(1))
        with patch("app.time.sleep", side_effect=lambda s: sleeps.append(s)):
            # one unhealthy poll at 2s, then ready
            manager.health_check_fn = MagicMock(side_effect=[False, True])
            self.assertTrue(manager._wait_healthy({"port": 9999, "health_path": "/health"},
                                                  timeout=30))
        self.assertEqual(sleeps, [0.5, 0.5, 0.5, 0.5])  # 2s in 0.5s slices
        # ticks at 0, 0.5, 1.0, 1.5, 2.0 - one per slice plus the closing one
        self.assertEqual(len(ticks), 5)
        self.assertLessEqual(manager.TICK_INTERVAL, 0.5)

    def test_the_pause_does_not_overshoot_a_short_poll_interval(self):
        sleeps = []
        manager = self.manager(poll_interval=0.3, tick_fn=lambda: None)
        with patch("app.time.sleep", side_effect=lambda s: sleeps.append(s)):
            manager._poll_pause()
        self.assertEqual(sleeps, [0.3])
