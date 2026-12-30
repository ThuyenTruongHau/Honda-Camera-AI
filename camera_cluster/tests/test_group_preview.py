"""Virtual leases and HTTP handlers only. No physical cameras, services or catalog."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi import Request

from api.preview import MAX_JPEG, stream
from core.config import Settings
from main import app
from repositories.cluster_repository import RamClusterRepository
from schemas.cluster import HeartbeatRequest, RegisterRequest
from services.cluster_runtime import ClusterRuntime


class GroupPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = root / "groups.json"
        self.switch(True)
        self.cfg = Settings(_env_file=None, cluster_group_config_path=str(self.path),
                            cluster_camera_config_path=str(root / "catalog.json"),
                            cluster_boot_state_path=str(root / "boot.json"),
                            cluster_lease_seconds=60, cluster_heartbeat_interval=3,
                            cluster_recovery_delay=0, cluster_preview_max_cameras=1)
        self.now = 1000.
        self.catalog = [dict(_id=f"cam{i:03}", camera_name=str(i), camera_path="rtsp://secret.invalid",
                             config_version=1, group_id="A" if i % 4 == 0 or i < 22 else "B",
                             inference_group_id="Different", roi=[]) for i in range(120)]
        self.workers = ["w1", "w2", "w3", "w4"]
        await self.start()
        self.addAsyncCleanup(self.stop)
        for module in ("api.roi", "api.cluster"):
            mock = patch(module + ".get_runtime", side_effect=lambda: self.rt)
            mock.start()
            self.addCleanup(mock.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    def switch(self, enabled):
        self.path.write_text(json.dumps({"groups": {"A": {"enabled": enabled}}}), encoding="utf-8-sig")

    async def start(self, delay=0):
        self.rt = ClusterRuntime(RamClusterRepository(self.catalog, epoch_base=int(self.now) * 1000),
                                 self.cfg, clock=lambda: self.now, startup_delay=delay)
        await self.rt.start(background=False)
        self.rt.disabled_cameras = {"separate": "A"}
        for wid in self.workers:
            await self.rt.register(RegisterRequest(worker_id=wid))
            await self.rt.heartbeat(HeartbeatRequest(worker_id=wid, ready=True))
        await self.rt.tick()
        await self.beat()

    async def stop(self):
        await self.rt.stop()

    async def beat(self):
        for wid in self.workers:
            items = [dict(camera_id=r["camera_id"], assignment_epoch=r["assignment_epoch"],
                          connected=True, detecting=True) for r in self.rt.repo.rows.values()
                     if r["owner_worker_id"] == wid]
            await self.rt.heartbeat(HeartbeatRequest(worker_id=wid, ready=True, cameras=items), preview_capable=True)

    async def step(self, times=1):
        for _ in range(times):
            self.now += 3
            await self.rt.tick()
            await self.beat()

    def owners(self, group=None):
        return {cid: (r["owner_worker_id"], r["assignment_epoch"]) for cid, r in self.rt.repo.rows.items()
                if r["owner_worker_id"] and (not group or self.rt.catalog[cid]["group_id"] == group)}

    def counts(self):
        counts = Counter(w for w, _ in self.owners().values())
        return [counts[w] for w in self.workers]

    async def test_120_hot_switch_preserves_other_owners_and_recovers_evenly(self):
        before = self.owners("A")
        other = self.owners("B")
        self.assertEqual(self.counts(), [30] * 4)
        self.switch(False)
        await self.step()
        self.assertEqual(self.owners("B"), other)
        self.assertFalse(self.owners("A"))
        self.assertEqual((await self.client.get("/api/roi/cameras/cam000/snapshot")).status_code, 409)
        self.assertEqual((await self.client.get("/api/preview/cam000/stream")).status_code, 409)
        info = await self.client.get("/api/camera-groups")
        self.assertNotIn("secret", info.text)
        self.assertEqual(sum(w["detecting"] for w in info.json()["workers"]), len(other))
        group, active = info.json()["groups"]
        self.assertEqual((group["total"], group["individually_disabled"], group["stopping"]), (len(before)+1, 1, len(before)))
        self.assertEqual(active["detecting"], len(other))
        self.switch(True)
        await self.step(18)
        self.assertFalse(self.owners("A"))  # still within the 60s lease
        self.assertEqual(len(self.rt.activation.pending), len(before))
        added, previous = 0, 0
        while self.rt.activation.pending:
            await self.step()
            self.assertEqual(self.owners("B"), other)
            active_count = len(self.owners("A"))
            if active_count > added:
                self.assertLessEqual(active_count - added, 3)
                self.assertGreaterEqual(self.now - previous, 10)
                added, previous = active_count, self.now
            self.assertLess(self.now, 1400)
        self.assertEqual(self.counts(), [30] * 4)
        self.assertTrue(all(self.owners()[cid][1] > epoch for cid, (_, epoch) in before.items()))
        self.assertNotIn("separate", self.owners())

    async def test_bad_file_restart_and_interrupted_batch(self):
        self.switch(False)
        await self.step()
        for raw in ('{', '{"groups":{"A":{"enabled":"false"}}}', '{"groups":{"A":{},"A":{"enabled":true}}}'):
            self.path.write_text(raw)
            await self.step()
            self.assertTrue(self.rt.groups.error)
            self.assertFalse(self.owners("A"))
        await self.stop()
        await self.start(delay=60)
        await self.step(21)
        self.assertFalse(self.owners("A"))
        self.switch(True)
        await self.step()
        self.assertEqual(len(self.owners("A")), 3)
        remaining = self.rt.activation.pending.copy()
        await self.stop()
        await self.start(delay=60)
        self.assertEqual(self.rt.activation.pending, remaining)
        self.switch(False)
        await self.step(22)
        self.assertFalse(self.owners("A"))
        self.assertFalse(self.rt.activation.pending)
        self.assertTrue(self.owners("B"))

    async def test_add_to_disabled_and_ungrouped_cameras(self):
        self.switch(False)
        await self.step()
        additions = [dict(self.catalog[0], _id="off"), dict(self.catalog[0], _id="on", group_id="Unknown")]
        self.assertEqual(await self.rt.add_cameras(additions, lambda: None), 1)
        await self.step()
        self.assertNotIn("off", self.owners())
        self.assertIn("on", self.owners())
        self.switch(True)
        await self.step(5)
        self.assertIn("off", self.owners())

    async def ticket(self):
        payload = dict(worker_id="w1", ready=True, cameras=[dict(camera_id="cam000",
                       assignment_epoch=self.rt.repo.rows["cam000"]["assignment_epoch"])])
        plain = await self.client.post("/cluster/heartbeat", json=payload)
        self.assertNotIn("preview_requests", plain.json())
        reply = await self.client.post("/cluster/heartbeat", json=payload, headers={"X-Camera-Preview": "1"})
        return reply.json()["preview_requests"][0]

    async def test_ticket_epoch_ttl_layers_stale_and_late_upload(self):
        hub = self.rt.preview
        ch = hub.subscribe("cam000", "111")
        self.assertIs(ch, hub.subscribe("cam000", "100"))
        self.assertIsNone(hub.subscribe("cam001", "111"))
        ticket = await self.ticket()
        path = "/api/preview/cam000/"
        jpeg = b"\xff\xd8\xffdata\xff\xd9"

        async def upload(content=jpeg, **overrides):
            params = dict(camera_id="cam000", worker_id="w1", assignment_epoch=ticket["assignment_epoch"],
                          captured_at=self.now)
            params.update(overrides)
            response = await self.client.post("/cluster/preview/frame", content=content, params=params,
                                              headers={"X-Preview-Ticket": ticket["ticket"]})
            return response.status_code

        self.assertEqual(await upload(worker_id="w2"), 409)
        self.assertEqual(await upload(assignment_epoch=0), 409)
        self.assertEqual(await upload(captured_at=self.now - 4), 409)
        self.assertEqual(await upload(content=b"0" * (MAX_JPEG + 1)), 413)
        self.assertEqual(await upload(content=b"bad"), 400)
        self.assertEqual(await upload(), 204)
        self.assertEqual(await upload(), 409)
        self.assertEqual((await self.client.get(path + "snapshot")).content, jpeg)
        info = (await self.client.get(path + "status")).json()
        self.assertEqual((info["preview"], info["viewers"]), ("streaming", 2))
        self.now += 4
        self.assertEqual((await self.client.get(path + "snapshot")).status_code, 409)
        self.assertEqual((await self.client.get(path + "status")).json()["preview"], "stale")
        await self.client.put(path + "layers?layers=100")
        self.assertEqual(await upload(), 409)
        ticket = await self.ticket()
        self.assertEqual(ticket["layers"], "100")
        self.assertEqual(await upload(), 204)
        await self.rt.apply_roi("cam000", [], lambda: None)
        self.assertEqual(await upload(), 409)
        ticket = await self.ticket()
        self.now += 11
        self.assertEqual(await upload(), 409)
        ticket = await self.ticket()
        self.switch(False)
        await self.step()
        self.assertEqual(await upload(), 409)
        self.assertFalse(ch.jpeg)
        hub.unsubscribe("cam000", ch)
        hub.unsubscribe("cam000", ch)
        self.assertFalse(hub.channels)

    async def test_stream_disconnect_releases_slot_even_without_a_frame(self):
        async def disconnected():
            return {"type": "http.disconnect"}

        async def discard(message):
            pass

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        waiting = await stream(Request(scope, disconnected), "cam000", layers="111", source={}, runtime=self.rt)
        await asyncio.wait_for(waiting(scope, disconnected, discard), 2)
        self.assertFalse(self.rt.preview.channels)
        for has_frame in (False, True):
            response = await stream(Request({"type": "http"}), "cam000", layers="111", source={}, runtime=self.rt)
            signal = asyncio.Event()
            if has_frame:
                ticket = await self.ticket()
                self.rt.preview.receive("cam000", ("w1", ticket["assignment_epoch"]), ticket["ticket"],
                                        self.now, b"jpeg", self.now)
            else:
                signal.set()
            parts = []

            async def send(message):
                if message.get("body"):
                    parts.append(message["body"])
                    signal.set()

            async def receive():
                await signal.wait()
                return {"type": "http.disconnect"}

            await asyncio.wait_for(response({"type": "http"}, receive, send), 2)
            self.assertFalse(self.rt.preview.channels)
            if has_frame:
                self.assertIn(b"Content-Type: image/jpeg", parts[0])
