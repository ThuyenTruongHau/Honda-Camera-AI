"""Local recovery and slow result delivery must not release camera ownership."""
import asyncio
import json
import queue
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from core.config import Settings
from schemas.cluster import AssignmentResponse
from services.cluster_capture import owns
from services.cluster_runtime import ClusterAIService


class AssignmentStabilityTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        service = ClusterAIService(Settings(_env_file=None, worker_id="AI-01",
                                           cluster_inference_batch_size=4))
        service.running = service.registered = True
        service.authority = {"cam1": {"epoch": 2, "deadline": time.monotonic() + 30}}
        service.assignments = {"cam1": {
            "camera_id": "cam1", "owner_worker_id": "AI-01", "assignment_epoch": 2,
            "lease_expires_at": time.time() + 30, "config_version": 1,
            "camera_path": "rtsp://offline.test/stream", "roi": [], "process": 0,
        }}
        service.frames = {("cam1", 2): {"captured_at": time.time()}}
        service.results = {("cam1", 2): {
            "camera_id": "cam1", "assignment_epoch": 2, "captured_at": time.time(),
            "points": {"123": {"label": "hang", "group_id": "AF"}},
        }}
        service.camera_health = {("cam1", 2): {"status": "STREAMING"}}
        service.health = {"ready": True, "busy_since": 0}
        service.model_started = time.monotonic()
        service.events = [queue.Queue()]
        service.commands = [queue.Queue()]
        service.processes = [Mock()]
        service.detector = Mock()
        return service

    async def watchdog_once(self, service):
        async def sleep(delay):
            if delay == 0.1:
                service.running = False
        with patch("services.cluster_runtime.asyncio.sleep", side_effect=sleep):
            await service._watchdog_loop()

    async def test_dead_or_timed_out_detector_keeps_capture_and_assignment(self):
        for failure in ("exited", "inference_timeout", "startup_timeout", "loading_timeout"):
            with self.subTest(failure=failure):
                service = self.service()
                if failure == "exited":
                    service.detector.is_alive.return_value = False
                else:
                    # terminate() makes the mocked process exit before join().
                    service.detector.is_alive.side_effect = [True, True, False]
                    if failure == "inference_timeout":
                        service.health["busy_since"] = time.monotonic() - 11
                    elif failure == "startup_timeout":
                        service.health["ready"] = False
                        service.model_started = time.monotonic() - 121
                    else:
                        service.health.update(initialized=True, ready=False,
                                              loading_since=time.monotonic() - 121)
                authority = dict(service.authority)
                assignments = dict(service.assignments)
                with patch.object(service, "_spawn_detector") as restart:
                    await self.watchdog_once(service)
                restart.assert_called_once_with()
                self.assertEqual(service.authority, authority)
                self.assertEqual(service.assignments, assignments)
                self.assertTrue(service.commands[0].empty(), "Detector recovery stopped RTSP")
                self.assertEqual(service.stopping, {})
                self.assertEqual(service.rejected, {})

    async def test_model_retry_state_does_not_restart_healthy_process_or_move_camera(self):
        service = self.service()
        service.model_started = time.monotonic() - 1000
        service.health.update(initialized=True, ready=False, error=True, loading_since=0)
        with patch.object(service, "_spawn_detector") as restart:
            await self.watchdog_once(service)
        restart.assert_not_called()
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertTrue(service.commands[0].empty())

    async def test_model_change_with_same_epoch_is_rejected(self):
        service = self.service()
        assignment = {k: v for k, v in service.assignments["cam1"].items() if k != "process"}
        assignment.update(model_id="hn_v1", inference_group_id="HN")
        response = AssignmentResponse(worker_id="AI-01", server_time=time.time(), assignments=[assignment])
        with self.assertRaisesRegex(ValueError, "new assignment epoch"):
            await service.reconcile(response, time.monotonic())
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertTrue(service.commands[0].empty())

    async def test_new_assignment_routes_capture_and_authority_to_its_model(self):
        service = self.service()
        assignment = {k: v for k, v in service.assignments["cam1"].items() if k != "process"}
        service.assignments.clear()
        service.authority.clear()
        assignment.update(model_id="hn_v1", inference_group_id="HN", group_id="BUSINESS")
        response = AssignmentResponse(worker_id="AI-01", server_time=time.time(), assignments=[assignment])
        await service.reconcile(response, time.monotonic())
        command = service.commands[0].get_nowait()
        self.assertEqual(command["assignment"]["model_id"], "hn_v1")
        self.assertEqual(command["assignment"]["group_id"], "BUSINESS")
        self.assertEqual(service.authority["cam1"]["model_id"], "hn_v1")

    async def test_failed_model_is_visible_in_camera_diagnostics(self):
        service = self.service()
        service.health.update(ready=False, models={"default": {"state": "failed"}})
        service.camera_health[("cam1", 2)]["last_frame_at"] = time.time()
        report = service.diagnostics()
        self.assertEqual(report["cameras"][0]["model_state"], "failed")
        self.assertTrue(report["cameras"][0]["connected"])
        self.assertFalse(report["cameras"][0]["detecting"])

    async def test_failed_capture_process_reopens_same_camera_and_epoch(self):
        service = self.service()
        service.processes[0].is_alive.return_value = False
        authority = dict(service.authority)

        def spawn(index):
            service.processes[index] = Mock()
            service.commands[index] = queue.Queue()

        with patch.object(service, "_spawn_capture", side_effect=spawn) as restart:
            await self.watchdog_once(service)
        restart.assert_called_once_with(0)
        command = service.commands[0].get_nowait()
        self.assertEqual(command["action"], "START")
        self.assertEqual(command["assignment"]["assignment_epoch"], 2)
        self.assertEqual(service.authority, authority)
        self.assertIn("cam1", service.assignments)
        self.assertEqual(service.rejected, {})
        self.assertEqual(service.results, {})

    async def test_unexpected_capture_thread_exit_restarts_locally(self):
        service = self.service()
        service.events[0].put({"camera_id": "cam1", "assignment_epoch": 2, "status": "STOPPED"})
        await self.watchdog_once(service)
        self.assertEqual(service.commands[0].get_nowait()["action"], "START")
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertIn("cam1", service.assignments)
        self.assertEqual(service.rejected, {})

    async def test_capture_recovery_does_not_restart_revoked_camera(self):
        service = self.service()
        service._stop_camera("cam1")
        service.events[0].put({"camera_id": "cam1", "assignment_epoch": 2, "status": "STOPPED"})
        await self.watchdog_once(service)
        self.assertNotIn("cam1", service.assignments)
        self.assertFalse(owns(service.authority, "cam1", 2))
        self.assertEqual(service.commands[0].get_nowait()["action"], "STOP")
        self.assertTrue(service.commands[0].empty())

    async def test_capture_process_restart_does_not_revive_revoked_camera(self):
        service = self.service()
        service._stop_camera("cam1")
        service.processes[0].is_alive.return_value = False
        with patch.object(service, "_spawn_capture"):
            await self.watchdog_once(service)
        self.assertNotIn("cam1", service.assignments)
        self.assertEqual(service.commands[0].get_nowait()["action"], "STOP")
        self.assertTrue(service.commands[0].empty())

    async def test_expired_lease_still_stops_capture(self):
        service = self.service()
        service.authority["cam1"]["deadline"] = time.monotonic() - 1
        await self.watchdog_once(service)
        self.assertFalse(owns(service.authority, "cam1", 2))
        self.assertIn("cam1", service.stopping)
        self.assertEqual(service.commands[0].get_nowait()["action"], "STOP")
        self.assertEqual(service.results, {})

    async def test_same_assignment_renews_without_reopening_camera(self):
        service = self.service()
        assignment = {k: v for k, v in service.assignments["cam1"].items() if k != "process"}
        response = AssignmentResponse(worker_id="AI-01", server_time=time.time(), assignments=[assignment])
        await service.reconcile(response, time.monotonic())
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertTrue(service.commands[0].empty())

    async def test_group_switch_does_not_mix_processes_or_restart_other_group(self):
        worker = self.service()
        worker.assignments["cam1"]["group_id"] = "HaNam"
        worker.commands = [queue.Queue() for _ in range(4)]
        worker.events = [queue.Queue() for _ in range(4)]
        worker.processes = [Mock() for _ in range(4)]
        base = {k: v for k, v in worker.assignments["cam1"].items() if k != "process"}
        cams = [base, dict(base, camera_id="cam2"), dict(base, camera_id="cam3", group_id="MSWE"),
                dict(base, camera_id="cam4", group_id="MSWE")]

        async def apply(items):
            response = AssignmentResponse(worker_id="AI-01", server_time=time.time(),
                                          capture_groups=["MSWE", "HaNam"], assignments=items)
            await worker.reconcile(response, time.monotonic())

        await apply(cams)
        self.assertEqual([worker.assignments[c["camera_id"]]["process"] for c in cams], [0, 1, 2, 3])
        for channel in worker.commands[1:]:
            self.assertEqual(channel.get_nowait()["action"], "START")
        worker.results["cam3", 2] = {"captured_at": time.time(), "points": {"456": {"label": "hang", "group_id": "MSWE"}}}
        await apply(cams[:2])
        self.assertNotIn(("cam3", 2), worker.results)
        self.assertEqual(set(worker.authority), {"cam1", "cam2"})
        self.assertEqual([q.get_nowait()["action"] for q in worker.commands[2:]], ["STOP", "STOP"])
        worker.stopping["cam3"] -= worker.settings.cluster_camera_stop_timeout + 1
        worker.processes[2].is_alive.side_effect = [True, True, False]
        worker.events[3].put(dict(camera_id="cam4", assignment_epoch=2))
        with patch.object(worker, "_spawn_capture") as restart:
            await self.watchdog_once(worker)
            restart.assert_called_once_with(2)
        for i in (0, 1):
            worker.processes[i].terminate.assert_not_called()
            self.assertTrue(worker.commands[i].empty())
        self.assertEqual(set(worker.assignments), {"cam1", "cam2"})
        self.assertEqual(worker._capture_inventory()[0]["assignment_epoch"], 2)

    async def test_revocation_excludes_stale_result_in_mixed_batch(self):
        worker = self.service()
        worker.results["revoked", 1] = {"camera_id": "revoked", "assignment_epoch": 1,
            "captured_at": time.time(), "points": {"987": {"label": "hang", "group_id": "MSWE"}}}

        def deliver(request):
            self.assertEqual(json.loads(request.content), {"123": {"label": "hang", "group_id": "AF"}})
            worker._stop_camera("cam1")
            worker._forget("cam1")
            self.assertTrue(worker._capture_inventory()[0]["stopping"])
            return httpx.Response(200, json={"status": "success"})

        async def finish(_):
            worker.running = False

        async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as client:
            worker.data_client = client
            with patch("services.cluster_runtime.asyncio.sleep", side_effect=finish):
                await worker._report_loop()
        self.assertIsNone(worker.delivery_error)
        self.assertIsNotNone(worker.last_delivery_ok)
        self.assertEqual(worker._capture_inventory(), [])
        self.assertEqual(worker.sent, {})

    async def test_slow_delivery_does_not_block_heartbeat_while_detector_is_unready(self):
        service = self.service()
        service.health["ready"] = False
        delivery_started, release_delivery, heartbeat_received = (asyncio.Event() for _ in range(3))

        async def deliver(request):
            delivery_started.set()
            await release_delivery.wait()
            return httpx.Response(200, json={"status": "success"})

        def heartbeat(request):
            body = json.loads(request.content)
            self.assertFalse(body["ready"])
            self.assertEqual(body["cameras"], [{"camera_id": "cam1", "assignment_epoch": 2}])
            heartbeat_received.set()
            assignment = {k: v for k, v in service.assignments["cam1"].items() if k != "process"}
            return httpx.Response(200, json={"worker_id": "AI-01", "server_time": time.time(),
                                            "assignments": [assignment]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as data_client, \
                httpx.AsyncClient(base_url="http://cluster", transport=httpx.MockTransport(heartbeat)) as client:
            service.data_client, service.client = data_client, client
            report_task = asyncio.create_task(service._report_loop())
            control_task = None
            try:
                await asyncio.wait_for(delivery_started.wait(), 1)
                control_task = asyncio.create_task(service._control_loop())
                await asyncio.wait_for(heartbeat_received.wait(), 1)
                self.assertFalse(release_delivery.is_set())
                self.assertTrue(owns(service.authority, "cam1", 2))
                self.assertTrue(service.commands[0].empty())
            finally:
                service.running = False
                release_delivery.set()
                tasks = [task for task in (report_task, control_task) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
