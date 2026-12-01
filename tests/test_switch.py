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
        self.store.save.assert_called()
        saved = self.store.save.call_args[0][0]
        self.assertIsNone(saved["current"])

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
        # status() must expose each model's context window + a switching field,
        # and switching must be None when idle (switch() clears it in finally).
        s = self.manager.status()
        self.assertIsNone(s["switching"])
        for mid in MODELS:
            self.assertEqual(s["models"][mid]["ctx"], MODELS[mid]["ctx"])
        self.assertEqual(s["models"]["qwen27b"]["ctx"], "128k")
        self.assertEqual(s["models"]["inkling2"]["ctx"], "256k")
        self.assertEqual(s["models"]["flashnext"]["ctx"], "512k")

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


if __name__ == "__main__":
    unittest.main()
