"""Real HTTP handlers, files and scheduler. Only RTSP and worker contact are simulated."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from core.camera_catalog import load_camera_catalog
from core.config import Settings
from main import app
from repositories.cluster_repository import RamClusterRepository
from schemas.cluster import HeartbeatRequest, RegisterRequest
from services.cluster_runtime import ClusterRuntime


API = "/api/roi/drafts"
LIVE = "/api/roi/cameras"


def camera(n):
    return dict(camera_id=f"cam{n}", camera_name=f"Cổng {n}",
                camera_path=f"rtsp://user:secret@@192.168.30.{n}:554/Streaming/Channels/102",
                group_id="HaNam", inference_group_id="Hanam", enabled=True, config_version=1,
                roi=[dict(name=str(10000 + n), x1=10, y1=11, x2=301, y2=300)])


class CameraDraftTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = root / "catalog.json"
        self.backups = root / "backups"
        self.settings = Settings(_env_file=None, cluster_camera_config_path=str(self.path),
                                 cluster_boot_state_path=str(root / "boot.json"), cluster_recovery_delay=0)
        self.data = dict(schema_version=2, inference_groups={"Hanam": {"model_id": "hn_v1"}},
                         cameras=[camera(i) for i in range(1, 112)])
        self.original = json.dumps(self.data, ensure_ascii=False).encode("utf-8-sig")
        self.path.write_bytes(self.original)
        self.now = 1000
        await self.restart()
        for mock in [patch("api.roi.get_runtime", side_effect=lambda: self.runtime),
                     patch("services.roi_editor.BACKUPS", self.backups)]:
            mock.start()
            self.addCleanup(mock.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.revision = (await self.listing())["revision"]

    async def restart(self):
        repo = RamClusterRepository(load_camera_catalog(self.path), epoch_base=500)
        self.runtime = ClusterRuntime(repo, self.settings, clock=lambda: self.now)
        await self.runtime.start(background=False)
        self.addAsyncCleanup(self.runtime.stop)

    async def listing(self):
        result = await self.client.get(API)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("secret", result.text)
        self.assertNotIn("camera_path", result.text)
        return result.json()

    async def save(self, item, status=200, original_id=""):
        payload = dict(revision=self.revision, original_id=original_id, camera=item)
        if item["camera_path"]:
            with patch("api.roi.snapshot_jpeg", return_value=b"jpg") as capture:
                preview = await self.client.post(API + "/preview", json=dict(
                    revision=self.revision, camera_path=item["camera_path"]))
                self.assertEqual(preview.content, b"jpg")
                capture.assert_called_once_with(item["camera_path"])
                payload["preview_key"] = preview.headers["X-Preview-Key"]
        response = await self.client.put(API, json=payload)
        self.assertNotIn("secret", response.text)
        self.assertEqual(response.status_code, status, response.text)
        if status == 200:
            self.revision = response.json()["revision"]
        return response.json()

    async def apply(self):
        return await self.client.post(API + "/apply", json=dict(revision=self.revision))

    async def tick(self, seconds=0, register=False):
        self.now += seconds
        rows = await self.runtime.repo.list_cameras()
        for wid in ("AI-1", "AI-2", "AI-3"):
            if register:
                await self.runtime.register(RegisterRequest(worker_id=wid))
            claims = [dict(camera_id=r["camera_id"], assignment_epoch=r["assignment_epoch"])
                      for r in rows if r["owner_worker_id"] == wid]
            await self.runtime.heartbeat(HeartbeatRequest(worker_id=wid, ready=True, cameras=claims))
        await self.runtime.tick()
        return {r["camera_id"]: (r["owner_worker_id"], r["assignment_epoch"])
                for r in await self.runtime.repo.list_cameras() if r["owner_worker_id"]}

    async def test_twenty_drafts_one_commit_no_old_camera_moves(self):
        before = await self.tick(register=True)
        self.assertEqual(len(before), 111)
        for i in range(112, 132):
            await self.save(camera(i))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.backups.exists())
        self.assertEqual(await self.tick(3), before)
        self.assertEqual(len(self.runtime.catalog), 111)
        self.assertEqual(len((await self.listing())["cameras"]), 20)
        replies = await asyncio.gather(self.apply(), self.apply())
        self.assertEqual(sorted(r.status_code for r in replies), [200, 409])
        self.assertEqual([p.read_bytes() for p in self.backups.iterdir()], [self.original])
        self.assertEqual((await self.listing())["cameras"], [])
        self.assertEqual(json.loads(self.path.read_bytes())["cameras"], [camera(i) for i in range(1, 132)])
        self.assertEqual(load_camera_catalog(self.path), self.runtime.repo.catalog)
        self.assertEqual((await self.client.get(LIVE + "/cam131/status")).json()["status"], "queued")
        for n in range(7):
            placement = await self.tick(1 if n else 0)
            self.assertEqual(len(placement), min(131, 111 + 3 * (n + 1)))
            self.assertTrue(before.items() <= placement.items())
            self.assertEqual(await self.tick(9), placement)
        self.assertEqual((await self.client.get(LIVE + "/cam131/status")).json()["status"], "confirmed")
        assigned = await self.runtime._response(placement["cam131"][0])
        new = next(a for a in assigned["assignments"] if a["camera_id"] == "cam131")
        self.assertEqual(new["assignment_epoch"], 501)
        self.assertEqual(new["model_id"], "hn_v1")
        self.assertNotIn("enabled", new)
        self.assertEqual(new["roi"], camera(131)["roi"])

    async def test_edit_remove_revision_and_restart(self):
        initial = self.revision
        await self.save(camera(112))
        await self.restart()
        self.assertEqual((await self.listing())["cameras"][0]["address"], "192.168.30.112:554")
        stale = await self.client.post(API + "/remove", json=dict(revision=initial, camera_id="cam112"))
        self.assertEqual(stale.status_code, 409)
        with patch("api.roi.snapshot_jpeg", return_value=b"jpg") as capture:
            res = await self.client.post(API + "/preview", json=dict(
                revision=self.revision, camera_path="", original_id="cam112"))
            self.assertEqual(res.status_code, 200)
            capture.assert_called_once_with(camera(112)["camera_path"])
        await self.save(dict(camera(112), camera_path="", camera_name="Updated", camera_id="renamed"),
                        original_id="cam112")
        await self.save(camera(113))
        result = await self.client.post(API + "/remove", json=dict(revision=self.revision, camera_id="cam113"))
        self.revision = result.json()["revision"]
        self.assertEqual((await self.apply()).status_code, 200)
        self.assertEqual(json.loads(self.path.read_bytes())["cameras"][-1],
                         dict(camera(112), camera_name="Updated", camera_id="renamed"))

    async def test_queue_survives_restart_without_workers_and_disabled_camera_stays_out(self):
        for i in range(112, 119):
            await self.save(dict(camera(i), enabled=i != 118))
        self.assertEqual((await self.apply()).json(), {"added": 7, "enabled": 6})
        await self.runtime.tick()
        self.assertEqual(len(self.runtime.activation.pending), 6)
        self.assertEqual(len(await self.tick(register=True)), 114)
        await self.restart()
        self.assertNotIn("cam118", self.runtime.catalog)
        self.assertEqual(len(self.runtime.activation.pending), 3)
        self.assertEqual(len(await self.tick(9, register=True)), 114)
        self.assertEqual(len(await self.tick(1)), 117)

    async def test_conflict_after_live_roi_edit_rejects_whole_batch(self):
        await self.save(camera(112))
        await self.save(camera(113))
        first = (await self.client.get(LIVE)).json()["cameras"][0]
        result = await self.client.put(LIVE + "/cam1", json=dict(
            revision=first["revision"], roi=[dict(first["roi"][0], name="end_10113")]))
        self.assertEqual(result.status_code, 200)
        original = self.path.read_bytes()
        self.assertEqual((await self.apply()).status_code, 422)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len((await self.listing())["cameras"]), 2)
        self.assertNotIn("cam112", self.runtime.catalog)
        await self.save(dict(camera(113), roi=camera(114)["roi"]), original_id="cam113")
        self.assertEqual((await self.apply()).status_code, 200)
        self.assertEqual(load_camera_catalog(self.path)[0]["roi"][0]["name"], "end_10113")

    async def test_preview_bound_to_url_and_no_credential_leak(self):
        for url in ("file:///etc/secret", "rtsp://127.0.0.1:554", "http://192.168.1.1:554",
                    "rtsp://10.0.0.1:80", "rtsp://user:secret@outside.invalid"):
            with patch("api.roi.snapshot_jpeg") as capture:
                response = await self.client.post(API + "/preview", json=dict(camera_path=url, revision="0"))
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("secret", response.text)
                capture.assert_not_called()
        for item in (camera(112), dict(camera(112), camera_id="a/b"), dict(camera(112), roi=[])):
            response = await self.client.put(API, json=dict(revision="0", camera=item))
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("secret", response.text)
        await self.save(camera(112))
        for bad in (dict(camera(113), camera_id="cam1"), dict(camera(113), camera_id="cam112"),
                    dict(camera(113), inference_group_id="bad"), dict(camera(113), roi=[]),
                    dict(camera(113), camera_path="rtsp://192.168.30.112/Streaming/Channels/102"),
                    dict(camera(113), roi=[dict(camera(112)["roi"][0], name="start_10112")])):
            await self.save(bad, 422)

    async def test_io_failure_retains_draft_and_ownership(self):
        await self.save(camera(112))
        replace = os.replace

        def fail_catalog(source, target):
            if target == self.path:
                raise PermissionError
            replace(source, target)

        with patch("os.replace", side_effect=fail_catalog):
            self.assertEqual((await self.apply()).status_code, 500)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertNotIn("cam112", self.runtime.catalog)
        self.assertEqual(self.runtime.activation.pending, [])
        await self.restart()
        self.assertEqual(self.runtime.activation.pending, [])
        self.assertEqual(len((await self.listing())["cameras"]), 1)
        self.assertEqual((await self.apply()).status_code, 200)

    async def test_empty_legacy_catalog(self):
        self.path.write_bytes(b"[]")
        await self.restart()
        await self.save(dict(camera(112), inference_group_id=""))
        self.assertEqual((await self.apply()).status_code, 200)
        self.assertEqual(self.runtime.catalog["cam112"]["model_id"], "default")

    async def test_edit_queued_roi_before_first_assignment(self):
        await self.save(camera(112))
        await self.apply()
        url = LIVE + "/cam112"
        row = (await self.client.get(url + "/status")).json()
        self.assertEqual(row["status"], "queued")
        roi = [dict(camera(112)["roi"][0], x1=50)]
        edit = await self.client.put(url, json=dict(revision=row["revision"], roi=roi))
        self.assertEqual(edit.json()["status"], "queued")
        placement = await self.tick(register=True)
        self.assertEqual(placement["cam112"][1], 501)
        self.assertEqual(self.runtime.catalog["cam112"]["roi"], roi)
