"""Run one AI service under an independent Windows watchdog.

The child and its multiprocessing descendants share a private Windows job.
A stalled event loop cannot prevent the parent from terminating that job.
"""
import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from core.config import Settings

logger = logging.getLogger("worker_supervisor")


class WindowsJob:
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel = kernel
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def attach(self, proc):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        try:
            if not self.kernel.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(self.handle)


def monitor(proc, pulse, timeout, startup_timeout=120, poll=1):
    started = last_change = time.monotonic()
    previous = None
    while proc.poll() is None:
        try:
            stamp = pulse.stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        now = time.monotonic()
        if stamp is not None and stamp != previous:
            last_change, previous = now, stamp
        limit = startup_timeout if previous is None else timeout
        if now - last_change >= limit:
            logger.error("WORKER_STALLED pid=%s timeout=%s started=%s", proc.pid, limit, previous is not None)
            return "stalled"
        time.sleep(poll)
    logger.warning("WORKER_EXIT pid=%s code=%s uptime=%.1f", proc.pid, proc.returncode, time.monotonic() - started)
    return "stopped" if proc.returncode == 0 else "failed"


def run_once(command, pulse, timeout, **options):
    # Each run has a fresh pulse file. Never act on a PID discovered by name or port.
    job = WindowsJob()
    proc = None
    try:
        proc = subprocess.Popen(command, env=dict(os.environ, AI_SUPERVISOR_PULSE=str(pulse)))
        try:
            job.attach(proc)
        except OSError:
            proc.kill()
            raise
        logger.info("WORKER_STARTED pid=%s", proc.pid)
        try:
            return monitor(proc, pulse, timeout, **options)
        except KeyboardInterrupt:
            # Ctrl+C also reaches uvicorn in the same console.
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
            raise
    finally:
        job.close()
        if proc is not None:
            proc.wait(timeout=10)


def main():
    settings = Settings()
    log_dir = Path(settings.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "supervisor.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    command = [sys.executable, "-u", "-m", "uvicorn", "main:app", *sys.argv[1:]]
    delay = 3
    try:
        while True:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="camera-worker-") as directory:
                result = run_once(command, Path(directory) / "pulse", settings.cluster_supervisor_timeout)
            if result == "stopped":
                return
            if time.monotonic() - started > 300:
                delay = 3
            logger.warning("WORKER_RESTART delay=%s reason=%s", delay, result)
            time.sleep(delay)
            delay = min(delay * 2, 60)
    except KeyboardInterrupt:
        logger.info("SUPERVISOR_STOP")


if __name__ == "__main__":
    main()
