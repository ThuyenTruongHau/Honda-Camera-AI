"""Real SQLite transactions and HTTP routes, virtual lease clock, no physical devices."""
import asyncio
import tempfile
import unittest
from pathlib import Path

import httpx

from core.config import Settings
from main import app
from repositories.camera_repository import CameraDatabase
from schemas.cluster import HeartbeatRequest, RegisterRequest
from services.cluster_runtime import start_runtime


class GroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.cfg = Settings(_env_file=None, cluster_database_path=str(Path(root.name) / "catalog.db"),
                            cluster_boot_state_path=str(Path(root.name) / "boot.json"),
                            cluster_recovery_delay=0, cluster_lease_seconds=60)
        # Deliberately skew groups across the four owners.
        self.cameras = [dict(camera_id=f"c{i:03}", group_id="MSWE" if i < 76 and i % 2 == 0 else "HaNam",
                             camera_path="rtsp://user:secret@camera.invalid",
                             roi=[dict(name=str(i), x1=1, y1=2, x2=3, y2=4)]) for i in range(111)]
        self.cameras.append(dict(self.cameras[-1], camera_id="never", enabled=False))
        self.db = CameraDatabase(self.cfg)
        self.db.create(self.cameras)
        self.now = 1000
        self.workers = ["w1", "w2", "w3", "w4"]
        self.rt = await start_runtime(self.cfg, clock=lambda: self.now, background=False)
        self.addAsyncCleanup(self.cleanup)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.now += 20
        await self.rt.tick()
        self.now += 20
        await self.rt.tick()
        self.now += 20
        for wid in self.workers:
            await self.rt.register(RegisterRequest(worker_id=wid))
        await self.advance(0)

    async def cleanup(self):
        await self.rt.stop()

    async def advance(self, seconds, workers=None):
        workers = self.workers if workers is None else workers
        for step in range(0, seconds + 1, 3):
            if step:
                self.now += 3
            for wid in workers:
                claims = [dict(camera_id=cid, assignment_epoch=r["assignment_epoch"])
                          for cid, r in self.rt.repo.rows.items() if r["owner_worker_id"] == wid]
                await self.rt.heartbeat(HeartbeatRequest(worker_id=wid, ready=True, cameras=claims,
                    captures=[dict(c, connected=True, detecting=True) for c in claims]))
            await self.rt.tick()

    def placement(self, gid):
        return {cid: (row["owner_worker_id"], row["assignment_epoch"])
                for cid, row in self.rt.repo.rows.items()
                if self.rt.catalog[cid]["group_id"] == gid and cid != "never"}

    async def switch(self, enabled, gid="MSWE"):
        version = self.rt.groups.states[gid]["version"]
        result = await self.client.put("/cluster/groups/" + gid, json=dict(enabled=enabled, expected_version=version))
        self.assertIn(result.status_code, [200, 202], result.text)
        return result.json()

    async def test_switch_keeps_other_group_and_barrier(self):
        before = self.placement("HaNam")
        old = self.placement("MSWE")
        self.assertEqual((len(before), len(old)), (73, 38))
        self.assertEqual((await self.switch(False))["pending_stop"], 38)
        self.assertEqual((await self.switch(False))["version"], 2)
        for wid in self.workers:
            response = await self.rt._response(wid)
            self.assertEqual(response["capture_groups"], ["HaNam", "MSWE"])
            self.assertTrue(all(a["group_id"] == "HaNam" for a in response["assignments"]))
        await self.advance(3)
        self.assertEqual((await self.client.get("/cluster/groups/MSWE")).json()["status"], "DISABLED")
        self.assertEqual((await self.switch(True))["waiting_lease"], 38)
        await self.advance(54)
        self.assertTrue(all(owner is None for owner, epoch in self.placement("MSWE").values()))
        await self.advance(12)
        self.assertTrue(all(owner and epoch > old[cid][1] for cid, (owner, epoch) in self.placement("MSWE").items()))
        self.assertEqual(self.placement("HaNam"), before)
        self.assertEqual((await self.client.get("/cluster/groups/MSWE")).json()["status"], "RUNNING")
        await self.switch(False, "HaNam")
        mswe = self.placement("MSWE")
        await self.advance(69)
        self.assertEqual(mswe, self.placement("MSWE"))
        await self.switch(False)
        await self.advance(66)
        self.assertTrue(all(not row["owner_worker_id"] for row in self.rt.repo.rows.values()))

    async def test_worker_failure_and_return_while_off(self):
        await self.switch(False)
        await self.advance(66, self.workers[:3])
        self.assertTrue(all(owner in self.workers[:3] for owner, _ in self.placement("HaNam").values()))
        await self.rt.register(RegisterRequest(worker_id="w4"))
        await self.advance(78)
        self.assertTrue(all(owner is None for owner, _ in self.placement("MSWE").values()))
        self.assertEqual({owner for owner, _ in self.placement("HaNam").values()}, set(self.workers))

    async def test_boot_resets_only_group_flags(self):
        await self.switch(False)
        previous = self.rt.repo.epoch_base
        await self.rt.stop()
        self.rt = await start_runtime(self.cfg, clock=lambda: self.now, background=False)
        self.assertGreater(self.rt.repo.epoch_base, previous)
        self.assertTrue(self.rt.groups.active("c000"))
        self.assertFalse(self.rt.groups.active("never"))
        self.assertEqual(self.db.history(1)[0]["action"], "boot_enable")
        with self.assertRaises(FileExistsError):
            self.db.create(self.cameras)

    async def test_api_conflicts_history_and_backup(self):
        for url in ("/groups", "/roi/assets/groups.css", "/roi/assets/groups.js", "/cluster/groups"):
            result = await self.client.get(url)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("secret", result.text)
        async def off():
            return await self.client.put("/cluster/groups/MSWE", json=dict(enabled=False, expected_version=1))
        results = await asyncio.gather(off(), off())
        self.assertEqual(sorted(r.status_code for r in results), [202, 409])
        log = await self.client.get("/cluster/config/history")
        self.assertEqual(log.json()[0]["action"], "disable")
        backup = await self.client.post("/cluster/config/backup")
        self.assertEqual(backup.status_code, 201)
        self.assertTrue((self.db.path.parent / "backups" / backup.json()["filename"]).is_file())
        self.assertEqual((await self.client.get("/cluster/groups/unknown")).status_code, 404)

    async def test_locked_database_does_not_block_control(self):
        before = self.placement("HaNam")
        with self.db.connection(write=True):
            task = asyncio.create_task(self.client.put("/cluster/groups/MSWE", json=dict(enabled=False, expected_version=1)))
            await asyncio.sleep(.05)
            await asyncio.wait_for(self.advance(3), timeout=.7)
            self.assertFalse(task.done())
            self.assertEqual((await task).status_code, 503)
        self.assertTrue(self.rt.groups.active("c000"))
        self.assertEqual(before, self.placement("HaNam"))
        await self.switch(False)
        self.assertTrue(self.rt.groups.database_ok)

    async def test_repeated_switches_preserve_active_epochs(self):
        before = self.placement("HaNam")
        for _ in range(100):
            await self.switch(False)
            await self.advance(0)
            await self.switch(True)
            # Fast-forward to the lease barrier, renewing other cameras along the way.
            for _ in range(3):
                self.now += 20
                await self.advance(0)
            self.assertEqual(before, self.placement("HaNam"))
            self.assertFalse(self.rt.groups.pending)
            self.assertTrue(all(owner for owner, _ in self.placement("MSWE").values()))
        self.assertEqual(len(self.rt.repo.rows), 112)
