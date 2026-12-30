"""Exercise the real shared-memory handoff with synthetic BGR frames only."""
import asyncio
import multiprocessing as mp
import queue
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import cv2
import httpx
import numpy as np

from core.config import Settings
from schemas.cluster import AssignmentResponse
from services.cluster_detector import infer_batch, select_batch
from services.cluster_runtime import ClusterAIService
from services.preview import CAPACITY, HEADER, PreviewService, PreviewWriter, read_slot, publish
from shared.diagnostics import draw_annotations


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = mp.get_context("spawn")
        self.slot = self.ctx.RawArray("B", CAPACITY)
        self.frame = np.zeros((480, 640, 3), dtype=np.uint8)
        self.roi = [dict(name="start_123", x1=25, y1=50, x2=100, y2=120)]
        self.req = dict(camera_id="cam", assignment_epoch=2, slot=0, layers="111", max_fps=5,
                        ttl_seconds=10, ticket="a"*32, jpeg_quality=75)
        self.item = dict(camera_id="cam", assignment_epoch=2, frame=self.frame, roi=self.roi,
                         captured_at=time.time(), group_id="AF",
                         preview=dict(self.req, deadline=time.monotonic()+10, offset=0))

    async def test_lease_preview_change_does_not_restart_camera(self):
        service = ClusterAIService(Settings(_env_file=None, worker_id="w"))
        service.preview = SimpleNamespace(until=0)
        service.authority, service.processes, service.commands = {}, [Mock()], [queue.Queue()]
        assignment = dict(camera_id="cam", owner_worker_id="w", assignment_epoch=2,
                          lease_expires_at=time.time()+60, config_version=1, camera_path="rtsp://invalid", roi=self.roi)
        reply = AssignmentResponse(worker_id="w", server_time=time.time(), assignments=[assignment],
                                   preview_requests=[self.req])
        started = time.monotonic()
        await service.reconcile(reply, started)
        self.assertAlmostEqual(service.preview.until, started + 10)
        grant = service.authority["cam"]
        self.assertEqual(grant["preview"]["ticket"], self.req["ticket"])
        frames = {("cam", 2): {k: v for k, v in self.item.items() if k != "preview"}}
        chosen = select_batch(frames, service.authority, {}, {}, {"cluster_max_frame_age": 10})
        self.assertEqual(chosen[0]["preview"], grant["preview"])
        self.assertNotIn("preview", frames["cam", 2])
        for requests in ([dict(self.req, assignment_epoch=1)], [dict(self.req, slot=80)], "invalid", [], None):
            reply.preview_requests = requests
            await service.reconcile(reply, started)
            self.assertNotIn("preview", service.authority["cam"])
            self.assertEqual(service.preview.until, 0)
        self.assertEqual(service.commands[0].qsize(), 1)
        self.assertEqual(service.commands[0].get()["action"], "START")

    def test_slow_consumer_only_sees_latest_intact_frame(self):
        writer = PreviewWriter([self.slot])
        writer.offer(self.item, [], {}, {"123": "trong"})
        seq, meta, pixels = read_slot(self.slot, 0)
        self.assertEqual(meta["labels"], {"123": "trong"})
        self.assertFalse(read_slot(self.slot, seq))
        self.frame[:] = 127
        writer.offer(self.item, [], {}, {"123": "hang"})
        self.assertIsNone(read_slot(self.slot, seq))  # rate limited
        self.item["preview"]["ticket"] = "b" * 32
        writer.offer(self.item, [], {}, {"123": "hang"})
        _, meta, pixels = read_slot(self.slot, seq)
        self.assertEqual(meta["labels"], {"123": "hang"})
        self.assertEqual(pixels[0], 127)
        self.slot[HEADER.size+5] ^= 1
        self.assertIsNone(read_slot(self.slot, 0))

    def test_overlay_and_jpeg_without_camera_credentials(self):
        writer = PreviewWriter([self.slot])
        writer.offer(self.item, [[150, 150, 190, 180, .98, 0]], ["package"], {"123": "hang"})
        _, meta, pixels = read_slot(self.slot, 0)
        overlay = draw_annotations(self.frame, meta["boxes"], self.roi, meta["labels"])
        self.assertEqual(overlay[50, 25].tolist(), [0, 0, 255])
        self.assertEqual(overlay[150, 150].tolist(), [255, 180, 0])
        no_boxes = draw_annotations(self.frame, meta["boxes"], self.roi, {"123": "trong"}, "100")
        self.assertEqual(no_boxes[50, 25].tolist(), [0, 255, 0])
        self.assertFalse(no_boxes[150, 150].any())
        self.assertFalse(self.frame.any())
        calls = []
        def upload(request):
            self.assertEqual(request.url.path, "/cluster/preview/frame")
            self.assertNotIn("ticket", str(request.url))
            self.assertEqual(request.headers["X-Preview-Ticket"], self.req["ticket"])
            calls.append(cv2.imdecode(np.frombuffer(request.content, dtype=np.uint8), cv2.IMREAD_COLOR))
            return httpx.Response(204)
        with httpx.Client(base_url="http://test.invalid", transport=httpx.MockTransport(upload)) as client:
            publish(client, "w", meta, pixels)
            publish(client, "w", dict(meta, deadline=0), pixels)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].shape, self.frame.shape)

    def test_failed_preview_cannot_fail_inference_or_modify_payload(self):
        preview = Mock()
        preview.offer.side_effect = OSError("encoder unavailable")
        model = Mock()
        model.predict.return_value = [SimpleNamespace(boxes=None, names={})]
        authority = {"cam": {"epoch": 2, "deadline": time.monotonic()+10}}
        result = {}
        infer_batch(model, "cpu", [self.item], authority, result, Mock(), preview)
        preview.offer.assert_called_once()
        self.assertEqual(result["cam", 2]["points"]["123"], {"label": "trong", "group_id": "AF"})
        self.assertNotIn("preview", result["cam", 2])
        self.assertNotIn("frame", result["cam", 2])

    async def test_encoder_crash_restart_and_idle_stop_independent_of_detector(self):
        # No frame is offered. The actual child has no reason to open any socket.
        service = PreviewService(self.ctx, "http://test.invalid", "w")
        self.addAsyncCleanup(service.close)
        self.assertIsNone(service.child)
        service.until = time.monotonic()+45

        async def wait_for_child(previous):
            for _ in range(130):
                await asyncio.sleep(.1)
                if service.child and service.child.pid != previous and service.child.is_alive():
                    seen = service.progress.value
                    await asyncio.sleep(.15)
                    if service.child and service.progress.value > seen:
                        return service.child.pid
            self.fail("Encoder did not make progress")

        first = await wait_for_child(None)
        service.child.terminate()
        second = await wait_for_child(first)
        self.assertNotEqual(first, second)
        service.until = 0
        for _ in range(40):
            if service.child is None:
                break
            await asyncio.sleep(.1)
        self.assertIsNone(service.child)
