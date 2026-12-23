"""ROI changes use a temporary SQLite catalog and simulated AI heartbeats, without live cameras."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import httpx
import numpy as np

from core.camera_catalog import read_catalog
from repositories.camera_repository import CameraDatabase, copy_database
from core.config import Settings
from main import app
from repositories.cluster_repository import RamClusterRepository
from schemas.cluster import HeartbeatRequest, RegisterRequest
from services.cluster_runtime import ClusterRuntime

API = "/api/roi/cameras"
BOX = {"name": "123", "x1": 0, "y1": 1, "x2": 640, "y2": 480}


class RoiEditorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "catalog.json"
        self.backups = self.path.parent / "backups"
        self.data = {
            "schema_version": 2, "inference_groups": {"one": {"model_id": "model"}},
            "cameras": [{"camera_id": cid, "camera_path": "rtsp://user:secret@offline.test",
                         "camera_name": "Cổng " + cid, "inference_group_id": "one",
                         "group_id": "AE5", "roi": [dict(BOX, name=point)]}
                        for cid, point in [("a", "123"), ("b", "456")]]}
        self.raw = (json.dumps(self.data, ensure_ascii=False, indent=2) + "\n").encode("utf-8-sig")
        self.path.write_bytes(self.raw)
        settings = Settings(_env_file=None, cluster_camera_config_path=str(self.path), cluster_recovery_delay=0)
        settings.cluster_database_path = str(self.path.with_suffix(".db"))
        self.db = CameraDatabase(settings)
        self.db.create(read_catalog(self.path))
        cameras, groups = self.db.boot()
        self.now = 1000
        self.runtime = ClusterRuntime(RamClusterRepository(cameras),
                                      settings, clock=lambda: self.now, database=self.db, groups=groups)
        await self.runtime.start(background=False)
        self.addAsyncCleanup(self.runtime.stop)
        for name, value in [("api.roi.get_runtime", self.runtime), ("api.cluster.get_runtime", self.runtime)]:
            proxy = patch(name, return_value=value) if name.endswith("get_runtime") else patch(name, value)
            proxy.start()
            self.addCleanup(proxy.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.listing = await self.client.get(API)
        self.camera = self.listing.json()["cameras"][0]
        self.edit = {"revision": self.camera["revision"], "roi": [dict(self.camera["roi"][0], x1=17)]}

    async def beat(self, rows):
        return await self.runtime.heartbeat(HeartbeatRequest(
            worker_id="AI", ready=True,
            cameras=[dict(camera_id=r["camera_id"], assignment_epoch=r["assignment_epoch"]) for r in rows]))

    async def test_only_edited_camera_reopens_and_old_claim_cannot_confirm(self):
        await self.runtime.register(RegisterRequest(worker_id="AI"))
        await self.beat([])
        await self.runtime.tick()
        repo = self.runtime.repo
        old = await repo.list_cameras()
        await self.beat(old)
        self.now += 2
        result = await self.client.put(API + "/a", json=self.edit)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "waiting")
        new = await repo.list_cameras()
        self.assertEqual(new[1], old[1])
        self.assertEqual(new[0], dict(old[0], assignment_epoch=old[0]["assignment_epoch"] + 1))
        response = await self.beat(old)
        self.assertEqual(response["assignments"][0]["roi"], self.edit["roi"])
        self.assertEqual((await repo.get_camera("a"))["lease_expires_at"], old[0]["lease_expires_at"])
        self.assertEqual((await self.client.get(API + "/a/status")).json()["status"], "waiting")
        await self.beat(new)
        self.assertEqual((await self.client.get(API + "/a/status")).json()["status"], "confirmed")
        again = await self.client.put(API + "/a", json=dict(self.edit, revision=result.json()["revision"]))
        self.assertEqual(again.json()["status"], "confirmed")
        self.assertEqual((await repo.get_camera("a"))["assignment_epoch"], new[0]["assignment_epoch"])
        self.assertFalse(self.backups.exists())

    async def test_unassigned_camera_backup_restart_and_preservation(self):
        response = await self.client.put(API + "/a", json=self.edit)
        self.assertEqual(response.json()["status"], "unassigned")
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertFalse(self.backups.exists())
        backup = self.db.backup()
        settings = self.runtime.config.model_copy(update={"cluster_database_path": str(self.path.parent / "restored.db")})
        restored = CameraDatabase(settings)
        copy_database(backup, restored.path)
        self.assertEqual(restored.export(), self.db.export())
        reloaded, _ = restored.boot()
        self.assertEqual(reloaded, await self.runtime.repo.load_catalog())
        self.assertEqual(reloaded[0]["roi"], self.runtime.catalog["a"]["roi"])
        self.assertEqual((await self.runtime.repo.get_camera("a"))["assignment_epoch"], 0)

    async def test_concurrent_edits_cannot_overwrite(self):
        a, b = await asyncio.gather(self.client.put(API + "/a", json=self.edit),
                                    self.client.put(API + "/a", json=dict(self.edit, roi=[dict(BOX, x1=19)])))
        self.assertEqual(sorted([a.status_code, b.status_code]), [200, 409])
        self.assertEqual(self.db.export()["cameras"][0]["roi"], self.runtime.catalog["a"]["roi"])

    async def test_external_edits_and_io_failure(self):
        with patch.object(self.db, "edit", side_effect=sqlite3.OperationalError):
            response = await self.client.put(API + "/a", json=self.edit)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertEqual(self.runtime.catalog["a"]["roi"], [BOX])
        self.db.edit("a", 1, [dict(BOX, name="987")], None)
        self.assertEqual((await self.client.put(API + "/a", json=self.edit)).status_code, 409)

    async def test_rtsp_only_keeps_roi_and_rotates_one_epoch(self):
        await self.runtime.register(RegisterRequest(worker_id="AI"))
        await self.beat([])
        await self.runtime.tick()
        before = await self.runtime.repo.list_cameras()
        edit = {"revision": self.camera["revision"], "rtsp": "rtsps://user:secret2@offline.test:554/stream"}
        result = await self.client.put(API + "/a", json=edit)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("secret", result.text)
        self.assertEqual(self.db.export()["cameras"][0]["camera_path"], edit["rtsp"])
        self.assertEqual(self.runtime.catalog["a"]["roi"], [BOX])
        after = await self.runtime.repo.list_cameras()
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[0], dict(before[0], assignment_epoch=before[0]["assignment_epoch"] + 1))
        self.assertEqual((await self.client.put(API + "/a", json=self.edit)).status_code, 409)
        for path in ["http://secret@invalid", "rtsp://", "rtsp://host:bad", "rtsp://host/invalid path"]:
            result = await self.client.put(API + "/a", json={"revision": (await self.client.get(API + "/a/status")).json()["revision"], "rtsp": path})
            self.assertEqual(result.status_code, 422)
            self.assertNotIn("secret", result.text)

    async def test_disabled_group_can_edit_but_never_open(self):
        await self.client.put("/cluster/groups/AE5", json={"enabled": False, "expected_version": 1})
        result = await self.client.put(API + "/a", json=dict(self.edit, rtsp="rtsp://camera.invalid/new"))
        self.assertEqual(result.json()["status"], "disabled")
        self.assertEqual((await self.client.get(API + "/a/snapshot")).status_code, 409)
        self.assertEqual(self.db.export()["cameras"][0]["roi"], self.edit["roi"])
        self.assertEqual(self.runtime.catalog["a"]["camera_path"], "rtsp://camera.invalid/new")

    async def test_invalid_edits(self):
        for rows in ([], [BOX, BOX], [dict(BOX, x1=640)], [dict(BOX, x1=1.5)], [dict(BOX, y1=2, y2=2)],
                     [dict(BOX, y2=481)], [dict(BOX, name="end_456")], [dict(BOX, name="bad")]):
            response = await self.client.put(API + "/a", json=dict(self.edit, roi=rows))
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertFalse(self.backups.exists())

    async def test_editor_and_snapshot(self):
        self.assertNotIn("secret", self.listing.text)
        self.assertNotIn("camera_path", self.listing.text)
        for url in ("/roi", "/roi/assets/editor.js", "/roi/assets/editor.css"):
            self.assertEqual((await self.client.get(url)).status_code, 200)
        with patch("cv2.VideoCapture") as capture:
            cap = capture.return_value
            cap.read.return_value = True, np.zeros((720, 1280, 3), dtype=np.uint8)
            response = await self.client.get(API + "/a/snapshot")
            self.assertEqual(response.headers["content-type"], "image/jpeg")
            decoded = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape, (480, 640, 3))
            cap.release.assert_called_once()
            cap.open.side_effect = RuntimeError("secret")
            response = await self.client.get(API + "/a/snapshot")
            self.assertEqual(response.status_code, 502)
            self.assertNotIn("secret", response.text)
            self.assertEqual(cap.release.call_count, 2)
            self.assertEqual((await self.client.get(API + "/missing/snapshot")).status_code, 404)
