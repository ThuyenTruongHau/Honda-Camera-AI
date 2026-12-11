"""Camera placement follows worker contact, never inference readiness."""
import unittest
from collections import Counter

from core.config import Settings
from repositories.cluster_repository import RamClusterRepository
from schemas.cluster import HeartbeatRequest, RegisterRequest
from services.cluster_runtime import ClusterRuntime


class AssignmentStabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1000.0
        settings = Settings(_env_file=None, cluster_recovery_delay=10)
        cameras = [{"_id": f"cam{i:03}", "camera_path": "rtsp://offline.test/stream",
                    "config_version": 1, "group_id": "AF", "roi": [],
                    "inference_group_id": f"group{i % 3}", "model_id": f"model{i % 3}"}
                   for i in range(100)]
        self.runtime = ClusterRuntime(RamClusterRepository(cameras), settings, clock=lambda: self.now)
        await self.runtime.start(background=False)
        self.workers = ["AI-01", "AI-02", "AI-03", "AI-04"]
        for wid in self.workers:
            await self.runtime.register(RegisterRequest(worker_id=wid))
        await self.heartbeat(self.workers)
        await self.advance(12, self.workers)

    async def asyncTearDown(self):
        await self.runtime.stop()

    async def heartbeat(self, workers, ready=True):
        rows = await self.runtime.repo.list_cameras()
        for wid in workers:
            claims = [{"camera_id": row["camera_id"], "assignment_epoch": row["assignment_epoch"]}
                      for row in rows if row["owner_worker_id"] == wid and row["lease_expires_at"] > self.now]
            await self.runtime.heartbeat(HeartbeatRequest(worker_id=wid, ready=ready, cameras=claims))

    async def advance(self, seconds, workers, ready=True):
        until = self.now + seconds
        while self.now < until:
            self.now = min(until, self.now + 3)
            await self.heartbeat(workers, ready=ready)
            await self.runtime.tick()

    async def placement(self):
        return {row["camera_id"]: (row["owner_worker_id"], row["assignment_epoch"])
                for row in await self.runtime.repo.list_cameras()}

    async def counts(self):
        return Counter(row["owner_worker_id"] for row in await self.runtime.repo.list_cameras())

    async def test_readiness_flapping_never_moves_cameras_or_resets_online_time(self):
        before = await self.placement()
        online_since = self.runtime.workers["AI-01"]["online_since"]
        events = len(self.runtime.repo.events)
        for ready in (False, True, False, True, False):
            await self.advance(12, self.workers, ready=ready)
            self.assertEqual(await self.placement(), before)
        self.assertEqual(self.runtime.workers["AI-01"]["online_since"], online_since)
        self.assertEqual(len(self.runtime.repo.events), events)
        self.assertFalse(self.runtime.workers["AI-01"]["ready"])

    async def test_unready_worker_renews_correct_claims(self):
        rows = await self.runtime.repo.list_cameras()
        row = next(row for row in rows if row["owner_worker_id"] == "AI-01")
        self.now += 3
        await self.heartbeat(self.workers, ready=False)
        renewed = await self.runtime.repo.get_camera(row["camera_id"])
        self.assertGreater(renewed["lease_expires_at"], row["lease_expires_at"])
        self.assertEqual(renewed["assignment_epoch"], row["assignment_epoch"])
        await self.runtime.tick()
        self.assertEqual(await self.counts(), dict.fromkeys(self.workers, 25))

    async def test_missing_heartbeat_fails_over_then_returning_worker_rebalances_once(self):
        before = await self.placement()
        survivors = self.workers[:3]
        await self.advance(9, survivors)
        self.assertEqual(await self.placement(), before, "Camera moved before its lease expired")
        await self.advance(12, survivors)
        self.assertEqual(await self.counts(), {"AI-01": 34, "AI-02": 33, "AI-03": 33})
        after_failure = await self.placement()
        for wid in survivors:
            response = await self.runtime._response(wid)
            for assignment in response["assignments"]:
                original = self.runtime.catalog[assignment["camera_id"]]
                self.assertEqual(assignment["model_id"], original["model_id"])
                self.assertEqual(assignment["inference_group_id"], original["inference_group_id"])
        for cid, (owner, epoch) in before.items():
            if owner == "AI-04":
                self.assertGreater(after_failure[cid][1], epoch)
            else:
                self.assertEqual(after_failure[cid], (owner, epoch))

        await self.runtime.register(RegisterRequest(worker_id="AI-04"))
        await self.heartbeat(self.workers, ready=False)
        await self.advance(9, self.workers, ready=False)
        self.assertEqual(await self.placement(), after_failure, "Rebalanced before recovery delay")
        await self.advance(36, self.workers, ready=False)
        self.assertEqual(await self.counts(), dict.fromkeys(self.workers, 25))
        stable = await self.placement()
        await self.advance(60, self.workers, ready=False)
        self.assertEqual(await self.placement(), stable)

    async def test_short_heartbeat_gap_keeps_ownership(self):
        before = await self.placement()
        await self.advance(6, self.workers[:3])
        await self.advance(30, self.workers, ready=False)
        self.assertEqual(await self.placement(), before)

    async def test_unready_worker_cannot_renew_another_workers_or_wrong_epoch_claim(self):
        rows = await self.runtime.repo.list_cameras()
        own = next(row for row in rows if row["owner_worker_id"] == "AI-01")
        other = next(row for row in rows if row["owner_worker_id"] == "AI-02")
        self.now += 1
        await self.runtime.heartbeat(HeartbeatRequest(worker_id="AI-01", ready=False, cameras=[
            {"camera_id": own["camera_id"], "assignment_epoch": own["assignment_epoch"] + 1},
            {"camera_id": other["camera_id"], "assignment_epoch": other["assignment_epoch"]},
        ]))
        for row in (own, other):
            self.assertEqual(await self.runtime.repo.get_camera(row["camera_id"]), row)

    async def test_expired_claim_cannot_be_revived_by_late_heartbeat(self):
        rows = await self.runtime.repo.list_cameras()
        row = next(row for row in rows if row["owner_worker_id"] == "AI-04")
        await self.advance(15, self.workers[:3])
        current = await self.runtime.repo.get_camera(row["camera_id"])
        self.assertNotEqual(current["owner_worker_id"], "AI-04")
        await self.runtime.heartbeat(HeartbeatRequest(worker_id="AI-04", ready=False, cameras=[
            {"camera_id": row["camera_id"], "assignment_epoch": row["assignment_epoch"]},
        ]))
        self.assertEqual(await self.runtime.repo.get_camera(row["camera_id"]), current)


if __name__ == "__main__":
    unittest.main()
