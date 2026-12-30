"""Run isolated camera functional suites and write machine-readable evidence.

Usage: .venv/Scripts/python.exe tools/run_camera_tests.py
       .venv/Scripts/python.exe tools/run_camera_tests.py --suite cluster
The process never contacts a deployed coordinator, RTSP camera or logic service.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
import unittest
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "cluster": ("camera_cluster", ["test_functional_scenarios", "test_assignment_stability",
                                   "test_cluster_api", "test_model_catalog", "test_roi_editor",
                                   "test_camera_drafts", "test_group_preview"]),
    "ai": ("ai_service", ["test_assignment_stability", "test_supervisor", "test_multi_model_inference", "test_model_pool",
                          "test_yolo_inference", "test_diagnostics.CaptureTests", "test_diagnostics.SpawnTests",
                          "test_diagnostics.HTTPDiagnosticTests", "test_diagnostics.SummaryTests", "test_live_preview"]),
}


class ReportResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def startTest(self, test):
        self.started = time.monotonic()
        super().startTest(test)

    def record(self, test, status, details=""):
        self.records.append({"id": test.id(), "description": test.shortDescription() or test.id(),
            "status": status, "duration_seconds": round(time.monotonic() - self.started, 4),
            "details": details, "checkpoints": getattr(test, "checkpoints", [])})

    def addSuccess(self, test):
        self.record(test, "PASS")
        super().addSuccess(test)

    def addFailure(self, test, error):
        self.record(test, "FAIL", self._exc_info_to_string(error, test))
        super().addFailure(test, error)

    def addError(self, test, error):
        self.record(test, "ERROR", self._exc_info_to_string(error, test))
        super().addError(test, error)

    def addSkip(self, test, reason):
        self.record(test, "SKIP", reason)
        super().addSkip(test, reason)

    def addSubTest(self, test, subtest, error):
        if error is not None:
            self.record(subtest, "FAIL", self._exc_info_to_string(error, test))
        super().addSubTest(test, subtest, error)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run_child(suite_name, report_path):
    service, modules = SUITES[suite_name]
    os.chdir(ROOT / service)
    sys.path[:0] = [str(ROOT / service), str(ROOT / service / "tests")]
    if suite_name == "ai":
        # Cold imports on Windows can outlast the synthetic frames' 3s TTL.
        # Import before setUp timestamps frames, as no new frames arrive in these tests.
        import ultralytics
    suite = unittest.defaultTestLoader.loadTestsFromNames(modules)
    result = unittest.TextTestRunner(verbosity=2, resultclass=ReportResult).run(suite)
    report = {"suite": suite_name, "successful": result.wasSuccessful(), "tests_run": result.testsRun,
              "failures": len(result.failures), "errors": len(result.errors), "skipped": len(result.skipped),
              "tests": result.records}
    write_json(report_path, report)
    return 0 if result.wasSuccessful() else 1


def run_parent(args):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = Path(args.output_dir).resolve() if args.output_dir else ROOT / "artifacts" / "camera-tests" / timestamp
    output.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(PYTHONIOENCODING="utf-8", LOG_LEVEL="WARNING",
               LOG_DIR=str(output / "logs"), YOLO_CONFIG_DIR=str(output / "ultralytics"))
    (output / "logs").mkdir(exist_ok=True)
    (output / "ultralytics").mkdir(exist_ok=True)
    # Group toggles on the local installation must never affect virtual workers.
    write_json(output / "groups.json", {"groups": {}})
    env["CLUSTER_GROUP_CONFIG_PATH"] = str(output / "groups.json")
    env["CLUSTER_BOOT_STATE_PATH"] = str(output / "test_boot.json")
    reports = []
    selected = list(SUITES) if args.suite == "all" else [args.suite]
    for name in selected:
        print(f"Running {name} suite (isolated, no live cameras)...", flush=True)
        report_path = output / f"{name}.json"
        command = [sys.executable, str(Path(__file__).resolve()), "--child", name, "--report", str(report_path)]
        started = time.monotonic()
        try:
            result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=300)
            log = result.stdout + result.stderr
            if report_path.exists():
                report = json.loads(report_path.read_text(encoding="utf-8"))
            else:
                report = {"suite": name, "successful": False, "tests_run": 0, "failures": 0,
                          "errors": 1, "tests": [], "error": "Child process did not produce a report"}
            report["successful"] = report["successful"] and result.returncode == 0
            report["exit_code"] = result.returncode
        except (OSError, subprocess.TimeoutExpired) as error:
            log = traceback.format_exc()
            report = {"suite": name, "successful": False, "tests_run": 0, "failures": 0,
                      "errors": 1, "tests": [], "error": str(error)}
        (output / f"{name}.log").write_text(log, encoding="utf-8")
        report["duration_seconds"] = round(time.monotonic() - started, 3)
        write_json(report_path, report)
        reports.append(report)
        status = "PASS" if report["successful"] else "FAIL"
        print(f"[{status}] {name}: {report['tests_run']} tests, {report['failures']} failures, {report['errors']} errors", flush=True)
        if not report["successful"]:
            print(log[-12000:], flush=True)
    summary = {"started_at_utc": timestamp, "mode": "isolated-simulation",
        "successful": all(report["successful"] for report in reports),
        "tests_run": sum(report["tests_run"] for report in reports),
        "scenario_config": {"cameras": 100, "workers": 4, "models": 5, "model_camera_counts": [30, 25, 20, 15, 10],
                            "lease_seconds": 60, "heartbeat_seconds": 3, "recovery_seconds": 10,
                            "rebalance_batch": 10, "clock": "virtual"},
        "limitations": ["Workers, model backends, RTSP and delivery faults are simulated or mocked.",
                        "No deployed services or production camera configuration are modified.",
                        "Real GPU inference and physical network/firewall behavior require manual testing."],
        "suites": reports}
    write_json(output / "report.json", summary)
    print(f"Report: {output / 'report.json'}", flush=True)
    print(f"{'PASS' if summary['successful'] else 'FAIL'}: {summary['tests_run']} tests", flush=True)
    return 0 if summary["successful"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("all", "cluster", "ai"), default="all")
    parser.add_argument("--output-dir", help="Report directory; defaults to artifacts/camera-tests/<UTC timestamp>")
    parser.add_argument("--child", choices=tuple(SUITES), help=argparse.SUPPRESS)
    parser.add_argument("--report", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        if args.report is None:
            parser.error("--child requires --report")
        return run_child(args.child, args.report)
    return run_parent(args)


if __name__ == "__main__":
    raise SystemExit(main())
