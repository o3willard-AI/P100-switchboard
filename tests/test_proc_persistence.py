"""wi-psb-08: a model started by one process, stopped by another.

`ModelManager` used to track process-group models in `self._procs` only, which
held while the long-running web service was the only caller. The CLI is the
primary interface now and every `switchboard switch` is a fresh process, so
invocation N had no record of the group invocation N-1 launched: `stop()` called
it "not launched by us" without killing anything and the port-free wait failed.
These tests drive real children (nothing mocked in the kill paths) so that the
record, the signal and the cleanup are exercised for real.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ModelManager, ProcStore, pgid_live_members  # noqa: E402


def spec(start, **over):
    base = {
        "name": "Fake", "kind": "process-group", "start": start, "cwd": "/tmp",
        "port": 18099, "health_path": "/health", "load_timeout_s": 5,
        "ctx": "1k", "model": "fake", "stop_grace_s": 2,
    }
    base.update(over)
    return base


def alive(pid):
    """Runnable, not merely present: a child this process has not reaped is a
    zombie (still a group member) as soon as it exits."""
    live = pgid_live_members(os.getpgid(pid))
    return bool(live) if live is not None else True


def wait_gone(pid, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def dead_pid():
    """A pid that has certainly exited (spawned and reaped)."""
    p = subprocess.Popen(["/bin/true"])
    pid = p.pid
    p.wait()
    return pid


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="psb08-")
        self.root = Path(self.tmp.name)
        self._kill = []

    def tearDown(self):
        # Never leave a child behind, even if an assertion fired first.
        for pid in self._kill:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self.tmp.cleanup()

    def manager(self, models, **over):
        kw = dict(models=models, state_dir=self.root, poll_interval=0,
                  health_check_fn=MagicMock(return_value=True),
                  wait_port_free_fn=MagicMock(return_value=True),
                  wait_vram_idle_fn=MagicMock(return_value=True))
        kw.update(over)
        return ModelManager(**kw)


class TestStartRecords(Base):
    def test_start_records_the_child_pid(self):
        m = self.manager({"fake": spec(["/bin/true"])})
        self.assertTrue(m.start("fake"))
        pid = ProcStore(self.root / "procs.json").get("fake")
        self.assertIsInstance(pid, int)
        self.assertEqual(json.loads((self.root / "procs.json").read_text()), {"fake": pid})

    def test_the_write_is_atomic_and_leaves_no_temp_file(self):
        m = self.manager({"fake": spec(["/bin/sleep", "300"])})
        m.start("fake")
        self._kill.append(ProcStore(self.root / "procs.json").get("fake"))
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        self.assertEqual(list(self.root.glob("procs.json*")), [self.root / "procs.json"])

    def test_record_survives_a_second_store_instance(self):
        """The file, not the object, is the handoff."""
        m = self.manager({"fake": spec(["/bin/sleep", "300"])})
        m.start("fake")
        pid = ProcStore(self.root / "procs.json").get("fake")
        self._kill.append(pid)
        self.assertEqual(ProcStore(self.root / "procs.json").get("fake"), pid)
        self.assertEqual(m.procs.get("fake"), pid)


class TestStopFromAnotherProcess(Base):
    """The point of the task: invocation N stops invocation N-1's group."""

    def test_a_fresh_manager_stops_a_group_it_did_not_start(self):
        models = {"fake": spec(["/bin/sleep", "300"])}
        first = self.manager(models)
        self.assertTrue(first.start("fake"))
        pid = first.procs.get("fake")
        self.assertIsNotNone(pid)
        self.assertTrue(alive(pid))

        second = self.manager(models)          # fresh process: empty _procs
        self.assertEqual(second._procs, {})
        self.assertTrue(second.stop("fake"))
        self.assertTrue(wait_gone(pid), "the group is still running")

    def test_the_record_is_cleaned_up_after_a_successful_stop(self):
        models = {"fake": spec(["/bin/sleep", "300"])}
        first = self.manager(models)
        first.start("fake")
        pid = first.procs.get("fake")

        second = self.manager(models)
        second.stop("fake")
        wait_gone(pid)
        self.assertIsNone(ProcStore(self.root / "procs.json").get("fake"),
                          "procs.json still lists a group that is gone")

    def test_it_waits_the_models_grace_then_escalates_to_sigkill(self):
        """A group that ignores SIGTERM is still stopped, after its declared grace."""
        models = {"stubborn": spec(["/bin/bash", "-c", "trap '' TERM; sleep 60"],
                                   stop_grace_s=1)}
        first = self.manager(models)
        first.start("stubborn")
        pid = first.procs.get("stubborn")
        self._kill.append(pid)

        second = self.manager(models)
        started = time.time()
        self.assertTrue(second.stop("stubborn"))
        elapsed = time.time() - started
        self.assertGreaterEqual(elapsed, 0.9, "SIGTERM grace was skipped")
        self.assertLess(elapsed, 4, "stop took far longer than the declared 1s grace")
        self.assertTrue(wait_gone(pid), "SIGKILL did not clear the group")

    def test_a_systemd_model_is_never_signalled(self):
        models = {"sysd": {"name": "Sysd", "kind": "systemd",
                           "start": ["/bin/true"], "stop": ["/bin/true"],
                           "port": 18098, "health_path": "/health",
                           "load_timeout_s": 5, "ctx": "1k", "model": "sysd"}}
        m = self.manager(models)
        with patch("app.os.killpg") as killpg:
            self.assertTrue(m.stop("sysd"))
        killpg.assert_not_called()
        self.assertEqual(ProcStore(self.root / "procs.json").load(), {})


class TestStaleness(Base):
    def test_a_pid_that_is_already_gone_is_success_not_an_error(self):
        m = self.manager({"fake": spec(["/bin/true"])})
        ProcStore(self.root / "procs.json").record("fake", dead_pid())
        self.assertTrue(m.stop("fake"))
        self.assertIsNone(ProcStore(self.root / "procs.json").get("fake"),
                          "a stale record should be dropped")

    def test_a_torn_record_reads_as_nothing_tracked(self):
        (self.root / "procs.json").write_text("{not json at all")
        m = self.manager({"fake": spec(["/bin/true"])})
        self.assertTrue(m.stop("fake"))
        self.assertEqual(ProcStore(self.root / "procs.json").load(), {})

    def test_a_successful_stop_of_our_own_launch_keeps_a_newer_record(self):
        """Same pid-scoping on the path that actually kills something: our group
        goes down, the record another process has just written stays."""
        models = {"fake": spec(["/bin/sleep", "300"])}
        m = self.manager(models)
        m.start("fake")                       # ours: tracked + recorded
        newer = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        self._kill.append(newer.pid)
        m.procs.record("fake", newer.pid)     # a newer launch, another process

        self.assertTrue(m.stop("fake"))
        self.assertEqual(ProcStore(self.root / "procs.json").get("fake"), newer.pid,
                         "stopping an older launch erased a newer record")
        self.assertTrue(alive(newer.pid))

    def test_stopping_an_old_launch_does_not_erase_a_newer_record(self):
        """forget(pid=...) is pid-scoped: another process's record survives."""
        models = {"fake": spec(["/bin/sleep", "300"])}
        newer = self.manager(models)
        newer.start("fake")
        newer_pid = newer.procs.get("fake")
        self._kill.append(newer_pid)

        old = self.manager(models)
        old._procs["fake"] = MagicMock(pid=dead_pid())   # ours, long gone
        self.assertTrue(old.stop("fake"))
        self.assertEqual(ProcStore(self.root / "procs.json").get("fake"), newer_pid)


class TestKeepingTheExistingBehaviour(Base):
    def test_a_model_this_process_launched_is_stopped_through_its_popen(self):
        proc = MagicMock(pid=os.getpid())
        m = self.manager({"fake": spec(["/bin/true"])})
        m._procs["fake"] = proc
        with patch("app.os.killpg") as killpg, patch("app.os.getpgid", return_value=4242):
            m.stop("fake")
        killpg.assert_called_once_with(4242, signal.SIGTERM)
        proc.wait.assert_called_once()

    def test_a_model_nothing_launched_returns_true_without_signalling(self):
        m = self.manager({"fake": spec(["/bin/true"])})
        with patch("app.os.killpg") as killpg:
            self.assertTrue(m.stop("fake"))
        killpg.assert_not_called()

    def test_the_cli_and_the_app_agree_on_the_file(self):
        import cli
        self.assertEqual(self.manager({"fake": spec(["/bin/true"])}).procs.path,
                         self.root / "procs.json")
        self.assertEqual(cli.default_manager().procs.path,
                         ModelManager().procs.path)
        self.assertEqual(cli.default_manager().procs.path.name, "procs.json")


class TestProcStore(Base):
    def test_get_and_forget_and_the_pid_scope(self):
        s = ProcStore(self.root / "procs.json")
        self.assertIsNone(s.get("fake"))
        s.record("fake", 11)
        self.assertEqual(s.get("fake"), 11)
        s.forget("fake", 22)          # a different pid: not ours to drop
        self.assertEqual(s.get("fake"), 11)
        s.forget("fake", 11)
        self.assertIsNone(s.get("fake"))
        s.forget("fake")              # idempotent
        self.assertIsNone(s.get("fake"))

    def test_the_store_makes_its_directory(self):
        nested = self.root / "a" / "b" / "procs.json"
        ProcStore(nested).record("fake", 7)
        self.assertEqual(json.loads(nested.read_text()), {"fake": 7})


if __name__ == "__main__":
    unittest.main()
