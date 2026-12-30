"""Only disposable Python children are started by the Windows tests."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import psutil

from core.config import Settings
from services.cluster_runtime import ClusterAIService
from supervisor import monitor, run_once


class SupervisorTests(unittest.TestCase):
    def test_master_unreachable_does_not_trigger_restart(self):
        service = ClusterAIService(Settings(_env_file=None, worker_id="test"))
        service.last_control_ok = None
        service.registered = False
        service.control_error = {"error_type": "ConnectTimeout"}
        with tempfile.TemporaryDirectory() as root:
            pulse = Path(root) / "pulse"
            service.pulse_path = str(pulse)
            service.last_control_step = time.monotonic()
            service._pulse(service.last_control_step)
            self.assertTrue(pulse.exists())
            previous = service.last_pulse
            service._pulse(previous + 90)
            self.assertEqual(service.last_pulse, previous)
            service.last_control_step = previous + 95
            service._pulse(previous + 95)
            self.assertEqual(service.last_pulse, previous + 95)

    def test_initialization_has_separate_timeout(self):
        proc = Mock(pid=123)
        proc.poll.return_value = None
        with tempfile.TemporaryDirectory() as root, patch("supervisor.time.sleep"), \
                patch("supervisor.time.monotonic", side_effect=[0, 1, 90, 120]):
            self.assertEqual(monitor(proc, Path(root) / "pulse", 75), "stalled")

    @unittest.skipUnless(os.name == "nt", "Windows job objects")
    def test_frozen_process_and_descendant_are_reaped_before_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            pulse = Path(root) / "pulse"
            child = (
                "import os,subprocess,sys,time,pathlib;"
                "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(20)']);"
                "pathlib.Path(os.environ['AI_SUPERVISOR_PULSE']).write_text(str(p.pid));"
                "time.sleep(20)"
            )
            self.assertEqual(run_once([sys.executable, "-c", child], pulse, .5, poll=.05, startup_timeout=8),
                             "stalled")
            pid = int(pulse.read_text())
            deadline = time.monotonic() + 3
            while psutil.pid_exists(pid) and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertFalse(psutil.pid_exists(pid))
            self.assertEqual(run_once([sys.executable, "-c", "pass"], Path(root) / "fresh", 5, poll=.05),
                             "stopped")
