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
        service.events = queue.Queue()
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

    async def test_adding_camera_starts_only_the_new_stream(self):
        service = self.service()
        current = service.assignments["cam1"]
        existing = {k: v for k, v in current.items() if k != "process"}
        new = dict(existing, camera_id="cam2", assignment_epoch=1,
                   inference_group_id="Hanam", model_id="hn_v1",
                   roi=[dict(name="10112", x1=10, y1=20, x2=40, y2=50)])
        reply = AssignmentResponse(worker_id="AI-01", server_time=time.time(),
                                   heartbeat_interval=3, assignments=[existing, new])
        await service.reconcile(reply, time.monotonic())
        self.assertIs(service.assignments["cam1"], current)
        self.assertIn(("cam1", 2), service.frames)
        self.assertFalse(service.stopping)
        command = service.commands[0].get_nowait()
        self.assertEqual(command["action"], "START")
        self.assertEqual(command["assignment"]["camera_id"], "cam2")
        await service.reconcile(reply, time.monotonic())
        self.assertTrue(service.commands[0].empty())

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
        service.events.put({"camera_id": "cam1", "assignment_epoch": 2, "status": "STOPPED"})
        await self.watchdog_once(service)
        self.assertEqual(service.commands[0].get_nowait()["action"], "START")
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertIn("cam1", service.assignments)
        self.assertEqual(service.rejected, {})

    async def test_capture_recovery_does_not_restart_revoked_camera(self):
        service = self.service()
        service._stop_camera("cam1")
        service.events.put({"camera_id": "cam1", "assignment_epoch": 2, "status": "STOPPED"})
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

    async def test_master_restart_drains_then_recovers_all_30_after_epoch_rollback(self):
        """Ten cameras overlap the new assignment. A previous boot must not fence them forever."""
        service = self.service()
        base = service.assignments.pop("cam1")
        base.pop("process")
        service.authority.clear()
        base["roi"] = [{"name": "123", "x1": 0, "y1": 0, "x2": 60, "y2": 60}]
        now = time.time()

        def assignment(n, generation):
            return dict(base, camera_id=f"cam{n}", assignment_epoch=(generation << 32) + 1,
                        lease_expires_at=now + 60)

        old = [assignment(n, 24) for n in range(30)]
        new = [assignment(n, 7) for n in range(20, 50)]
        await service.reconcile(AssignmentResponse(worker_id=service.worker_id, server_time=now,
                                                  assignments=old), time.monotonic())
        self.assertEqual(len(service.assignments), 30)
        service.commands[0] = queue.Queue()
        calls = []

        def respond(request):
            calls.append(request.url.path)
            if len(calls) == 1:
                return httpx.Response(409)
            if request.url.path == "/cluster/register":
                self.assertFalse(service.assignments)
                return httpx.Response(200, json={})
            return httpx.Response(200, json=dict(worker_id=service.worker_id, server_time=now, assignments=new))

        async def drive(_):
            if len(calls) == 1:
                self.assertFalse(service.authority)
                self.assertEqual(len(service.stopping), 30)
                for row in old:
                    service.events.put(dict(camera_id=row["camera_id"], assignment_epoch=row["assignment_epoch"]))
                await self.watchdog_once(service)
                self.assertEqual(len(service.rejected), 30)
                service.running = True
            else:
                service.running = False

        async with httpx.AsyncClient(base_url="http://cluster", transport=httpx.MockTransport(respond)) as client:
            service.client = client
            with patch("services.cluster_runtime.asyncio.sleep", side_effect=drive):
                await service._control_loop()
        self.assertEqual(calls, ["/cluster/heartbeat", "/cluster/register", "/cluster/heartbeat"])
        self.assertEqual(set(service.assignments), {row["camera_id"] for row in new})
        self.assertEqual(len(service.authority), 30)
        self.assertFalse(service._missing_assignments())
        self.assertEqual(service.commands[0].qsize(), 60)  # 30 STOP and 30 START
        service.running = True
        service.events.put(dict(camera_id="cam21", assignment_epoch=old[21]["assignment_epoch"]))
        await self.watchdog_once(service)
        self.assertEqual(service.commands[0].qsize(), 60)
        self.assertEqual(len(service.assignments), 30)

    async def test_no_register_or_clear_fences_until_old_streams_are_stopped(self):
        service = self.service()
        service.registered = False
        service.rejected["previous"] = 90
        self.assertFalse(await service._register())
        self.assertIn("cam1", service.stopping)
        self.assertFalse(await service._register())
        self.assertEqual(service.commands[0].qsize(), 1)
        self.assertEqual(service.rejected, {"previous": 90})

    async def test_same_session_rejected_epoch_does_not_restart(self):
        service = self.service()
        record = dict(service.assignments["cam1"])
        record.pop("process")
        service._stop_camera("cam1")
        service.events.put(dict(camera_id="cam1", assignment_epoch=2))
        await self.watchdog_once(service)
        reply = AssignmentResponse(worker_id=service.worker_id, server_time=time.time(), assignments=[record])
        await service.reconcile(reply, time.monotonic())
        self.assertFalse(service.assignments)
        self.assertEqual(service._missing_assignments(), ["cam1"])

    async def test_lost_register_response_preserves_epoch_fences(self):
        service = self.service()
        service.registered = False
        service.assignments.clear()
        service.authority.clear()
        service.rejected["cam1"] = 2
        async with httpx.AsyncClient(base_url="http://cluster", transport=httpx.MockTransport(
                lambda request: httpx.Response(503))) as client:
            service.client = client
            with self.assertRaises(httpx.HTTPStatusError):
                await service._register()
        self.assertFalse(service.registered)
        self.assertEqual(service.rejected, {"cam1": 2})

    async def test_hung_capture_is_recovered_without_expiring_worker_lease(self):
        service = self.service()
        service.capture_started["cam1"] = time.monotonic() - 100
        service.camera_health["cam1", 2].update(status="CONNECTING", progress_at=time.monotonic() - 100)
        service.processes[0].is_alive.side_effect = [True, True, False]
        with patch.object(service, "_spawn_capture") as restart:
            await self.watchdog_once(service)
        restart.assert_called_once_with(0)
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertEqual(service.commands[0].get_nowait()["action"], "START")

    async def test_rtsp_retry_progress_is_not_a_stuck_capture(self):
        service = self.service()
        service.capture_started["cam1"] = time.monotonic() - 100
        service.camera_health["cam1", 2].update(status="OPEN_FAILED", progress_at=time.monotonic())
        with patch.object(service, "_spawn_capture") as restart:
            await self.watchdog_once(service)
        restart.assert_not_called()

    async def test_same_assignment_renews_without_reopening_camera(self):
        service = self.service()
        assignment = {k: v for k, v in service.assignments["cam1"].items() if k != "process"}
        response = AssignmentResponse(worker_id="AI-01", server_time=time.time(), assignments=[assignment])
        await service.reconcile(response, time.monotonic())
        self.assertTrue(owns(service.authority, "cam1", 2))
        self.assertTrue(service.commands[0].empty())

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
