"""Unit tests for ModelManager.switch (mocked subprocess/health layer).

Covers the [DONE]-gate behaviors without a live GPU box:
- stop-then-start ordering (stop current BEFORE start target)
- shared :8080 handling (wait for the port to free after stop)
- health-poll timeout (unhealthy target -> switch reports failure)
- NO pkill string matching (assert the stop path uses killpg)
- setsid usage on start (start_new_session=True)
- systemd branch never spawns a child process for qwen27b
"""

import os
import signal
import subprocess
import sys
import threading
import unittest
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ModelManager, MODELS


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.wait = MagicMock(return_value=0)


class TestSwitchOrdering(unittest.TestCase):
    def setUp(self):
        self.store = MagicMock()
        self.store.load.return_value = {
            "current": "inkling2", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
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
        self.assertLess(calls.index(("stop", "inkling2")), calls.index(("start", "flashnext")))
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
        # target: qwen27b (1234) and inkling2 (8080), in registry order.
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
            result = self.manager.switch("flashnext")  # current=inkling2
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
        self.assertEqual(result["current"], "inkling2")
        self.assertIsNone(self.manager._switching)

    def test_unknown_model_rejected(self):
        with patch.object(self.manager, "stop") as mock_stop:
            result = self.manager.switch("bogus")
        self.assertFalse(result["success"])
        mock_stop.assert_not_called()

    def test_switch_to_current_is_noop(self):
        with patch.object(self.manager, "stop") as mock_stop, \
             patch.object(self.manager, "start") as mock_start:
            result = self.manager.switch("inkling2")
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
        self.assertEqual(s["models"]["inkling2"]["ctx"], "256k")
        self.assertEqual(s["models"]["flashnext"]["ctx"], "512k")
        self.assertEqual(s["models"]["qwen27b"]["model"], "Qwen3.8-27B")
        self.assertEqual(s["models"]["inkling2"]["model"], "inkling2-mini")
        self.assertEqual(s["models"]["flashnext"]["model"], "qwen3.8-flash-next-ud-q4_k_xl")

    def test_stop_uses_killpg_never_pkill(self):
        self.manager._procs["inkling2"] = FakeProc(pid=4242)
        with patch("app.subprocess.run") as mock_run, \
             patch("os.killpg") as mock_killpg, \
             patch("os.getpgid", return_value=4242):
            result = self.manager.stop("inkling2")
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
            self.assertTrue(self.manager.start("inkling2"))
        kwargs = mock_popen.call_args[1]
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
        mock_popen.assert_called_once_with(
            MODELS["inkling2"]["start"],
            cwd=MODELS["inkling2"]["cwd"],
            stdout=unittest.mock.ANY,
            stderr=subprocess.STDOUT,
            start_new_session=True,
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
            "current": "inkling2", "last_switch": None, "history": [],
        }
        self.manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
        )

    def test_switching_states_during_switch(self):
        # from-model ("Switching Out" even though it is also current),
        # to-model ("Switching In"), third ("stopped").
        with self.manager._lock:
            self.manager._switching = {"from": "inkling2", "to": "flashnext"}
        status = self.manager.status()
        self.assertEqual(status["models"]["inkling2"]["status"], "Switching Out")
        self.assertEqual(status["models"]["flashnext"]["status"], "Switching In")
        self.assertEqual(status["models"]["qwen27b"]["status"], "stopped")

    def test_port_free_failure_clears_switching_flag(self):
        manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=False),  # port never frees
            poll_interval=0,
        )
        with patch.object(manager, "stop", return_value=True):
            result = manager.switch("flashnext")
        self.assertFalse(result["success"])
        self.assertIn("could not free port", result["error"])
        self.assertIsNone(manager._switching)
        # Consistent rule: current preserved, no state write
        self.assertEqual(result["current"], "inkling2")

    def test_flag_cleared_when_exception_escapes_try(self):
        manager = ModelManager(
            store=self.store,
            health_check_fn=MagicMock(return_value=True),
            wait_port_free_fn=MagicMock(return_value=True),
            poll_interval=0,
            wait_vram_idle_fn=MagicMock(return_value=True),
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
        # inkling2: 4th positional arg (HOST) after the patch script lands
        self.assertIn("0.0.0.0", MODELS["inkling2"]["start"])
        self.assertEqual(
            MODELS["inkling2"]["start"],
            ["bash", "engine-inkling2/run.sh", "/data/inkling2", "256k", "8080", "0.0.0.0"],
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
        self.assertEqual(MODELS["inkling2"]["port"], 8080)
        self.assertEqual(MODELS["flashnext"]["port"], 8081)


class TestPersistentServiceUnit(unittest.TestCase):
    """MSW-07: the persistent user unit file exists with the required
    directives (no auto-start of any model; /usr/bin/python3 only)."""

    def test_unit_file_exists_with_required_directives(self):
        from pathlib import Path
        unit = Path(__file__).parent.parent / "systemd" / "model-switcher.service"
        self.assertTrue(unit.exists(), "systemd/model-switcher.service missing")
        text = unit.read_text()
        for directive in (
            "ExecStart=/usr/bin/python3 app.py",
            "WorkingDirectory=%h/model-switcher",
            "Restart=on-failure",
            "WantedBy=default.target",
        ):
            self.assertIn(directive, text, f"directive missing: {directive}")

    def test_unit_does_not_autostart_models_or_use_user_flag(self):
        from pathlib import Path
        text = (Path(__file__).parent.parent / "systemd"
                / "model-switcher.service").read_text()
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
            result = self.manager.switch("inkling2")
        self.assertTrue(result["success"])
        self.assertLess(order.index("stop"), order.index("vram"))
        self.assertLess(order.index("vram"), order.index("start"))

    def test_vram_not_idle_blocks_switch_and_keeps_current(self):
        with patch.object(self.manager, "stop", return_value=True) as mock_stop, \
             patch.object(self.manager, "start", return_value=True) as mock_start, \
             patch.object(self.manager, "wait_vram_idle_fn", return_value=False):
            result = self.manager.switch("inkling2")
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


if __name__ == "__main__":
    unittest.main()
