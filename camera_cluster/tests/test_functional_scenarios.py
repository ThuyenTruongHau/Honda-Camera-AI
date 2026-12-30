"""Functional scenarios with real control HTTP handlers and simulated worker contact.

No listener is opened: ASGITransport calls a private application in this process.
Time is virtual, cameras use reserved .invalid URLs, and boot state is temporary.
Run from the repository root with run_camera_tests.ps1 for JSON reports.
"""
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from api.cluster import router
from core.camera_catalog import load_camera_catalog
from core.config import Settings
from core.local_master_session import LocalMasterSession
from repositories.cluster_repository import RamClusterRepository
from services.cluster_runtime import ClusterRuntime


class CameraDistributionScenarios(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1000.0
        self.checkpoints = []
        self.directory = tempfile.TemporaryDirectory(prefix="camera-functional-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = Settings(_env_file=None, cluster_lease_seconds=60,
            cluster_heartbeat_interval=3, cluster_tick_seconds=1, cluster_recovery_delay=10,
            cluster_rebalance_batch=10, cluster_history_limit=10000)
        self.worker_ids = [f"AI-{i:02}" for i in range(1, 5)]
        self.workers = {wid: {"running": True, "contact": True, "ready": True,
                             "assignments": {}, "next_heartbeat": self.now}
                        for wid in self.worker_ids}
        self.cameras = self.make_catalog(100)
        self.runtime = None
        await self.start_master()
        app = FastAPI()
        app.include_router(router)
        self.runtime_patch = patch("api.cluster.get_runtime", side_effect=lambda: self.runtime)
        self.runtime_patch.start()
        self.addCleanup(self.runtime_patch.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.invalid")
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.stop_master)
        for wid in self.worker_ids:
            await self.register(wid)
        await self.advance(70)
        self.assert_counts([25, 25, 25, 25])

    def make_catalog(self, count):
        cameras = []
        for i in range(count):
            group = "A" if i < 30 else "B" if i < 55 else "C" if i < 75 else "D" if i < 90 else "E"
            cameras.append({"camera_id": f"cam{i + 1:03}", "camera_path": "rtsp://camera.invalid/stream",
                "group_id": "BUSINESS", "inference_group_id": group,
                "roi": [{"name": str(10000000 + i), "x1": 0, "y1": 0, "x2": 100, "y2": 100}]})
        path = self.root / f"catalog-{count}.json"
        path.write_text(json.dumps({"schema_version": 2,
            "inference_groups": {group: {"model_id": f"model_{group}"} for group in "ABCDE"},
            "cameras": cameras}), encoding="utf-8")
        return load_camera_catalog(path)

    async def start_master(self):
        session = LocalMasterSession(self.root / "cluster_boot.json").open()
        self.runtime = ClusterRuntime(RamClusterRepository(self.cameras, epoch_base=session.epoch_base,
            history_limit=10000), self.settings, clock=lambda: self.now, startup_delay=60)
        self.runtime.local_session = session
        try:
            await self.runtime.start(background=False)
        except BaseException:
            session.close()
            raise

    async def stop_master(self):
        if self.runtime is not None:
            await self.runtime.stop()

    async def register(self, wid):
        worker = self.workers[wid]
        worker.update(running=True, contact=True, assignments={}, next_heartbeat=self.now)
        response = await self.client.post("/cluster/register", json={"worker_id": wid})
        self.assertEqual(response.status_code, 200, response.text)

    async def heartbeat(self, wid):
        worker = self.workers[wid]
        claims = [{"camera_id": cid, "assignment_epoch": assignment["assignment_epoch"]}
                  for cid, assignment in worker["assignments"].items()
                  if assignment["lease_expires_at"] - 1 > self.now]
        response = await self.client.post("/cluster/heartbeat", json={
            "worker_id": wid, "ready": worker["ready"], "cameras": claims})
        if response.status_code == 409:
            await self.register(wid)
            return
        self.assertEqual(response.status_code, 200, response.text)
        worker["assignments"] = {row["camera_id"]: row for row in response.json()["assignments"]}
        worker["next_heartbeat"] = self.now + 3

    async def advance(self, seconds):
        for _ in range(seconds):
            self.now += 1
            for wid, worker in self.workers.items():
                if worker["running"] and worker["contact"] and self.now >= worker["next_heartbeat"]:
                    await self.heartbeat(wid)
            await self.runtime.tick()
            self.assert_authority_and_routes()

    def assert_authority_and_routes(self):
        owners = {}
        for wid, worker in self.workers.items():
            if not worker["running"]:
                continue
            for cid, assignment in worker["assignments"].items():
                original = self.runtime.catalog[cid]
                for field in ("inference_group_id", "model_id", "group_id", "roi"):
                    self.assertEqual(assignment[field], original[field], f"{cid}: wrong {field}")
                if assignment["lease_expires_at"] - 1 <= self.now:
                    continue
                self.assertNotIn(cid, owners, f"{cid}: overlapping simulated worker authority")
                owners[cid] = wid
                row = self.runtime.repo.rows[cid]
                self.assertIn(row["owner_worker_id"], (None, wid))
                if row["owner_worker_id"] == wid:
                    self.assertEqual(row["assignment_epoch"], assignment["assignment_epoch"])

    def placement(self):
        return {cid: (row["owner_worker_id"], row["assignment_epoch"])
                for cid, row in self.runtime.repo.rows.items()}

    def assert_counts(self, expected):
        counts = Counter(row["owner_worker_id"] for row in self.runtime.repo.rows.values())
        self.assertEqual([counts[wid] for wid in self.worker_ids], expected)
        self.assertEqual(counts[None], 0)
        self.assertEqual(sum(counts.values()), len(self.cameras))

    async def checkpoint(self, label):
        response = await self.client.get("/cluster/state")
        self.assertEqual(response.status_code, 200)
        state = response.json()
        self.checkpoints.append({"label": label, "virtual_time": self.now,
            "counts": dict(Counter(row["owner_worker_id"] or "UNASSIGNED" for row in state["cameras"])),
            "workers": state["workers"], "cameras": state["cameras"]})

    async def test_tc01_initial_distribution(self):
        """TC01: 100 cameras, four workers, 25 per worker."""
        self.assert_counts([25, 25, 25, 25])
        await self.checkpoint("initial-balanced")

    async def test_tc02_stable_for_thirty_minutes(self):
        """TC02: 30 simulated minutes without ownership or epoch churn."""
        await self.checkpoint("before")
        before = self.placement()
        await self.advance(30 * 60)
        self.assertEqual(self.placement(), before)
        await self.checkpoint("after-30-minutes")

    async def test_tc03_worker_stops_while_host_is_available(self):
        """TC03: stop worker contact; preserve survivors and hand over only expired leases."""
        before = self.placement()
        await self.checkpoint("before-stop")
        self.workers["AI-04"]["running"] = False
        await self.advance(10)
        self.assertEqual(self.placement(), before)
        await self.checkpoint("before-lease-expiry")
        await self.advance(55)
        self.assert_counts([34, 33, 33, 0])
        for cid, (owner, epoch) in before.items():
            if owner == "AI-04":
                self.assertGreater(self.placement()[cid][1], epoch)
            else:
                self.assertEqual(self.placement()[cid], (owner, epoch))
        await self.checkpoint("after-failover")

    async def test_tc04_worker_returns_and_stays_balanced(self):
        """TC04: recovered worker joins after delay, then 25 each without repeated movement."""
        self.workers["AI-04"]["running"] = False
        await self.advance(65)
        await self.checkpoint("three-workers")
        before = self.placement()
        await self.register("AI-04")
        await self.advance(9)
        self.assertEqual(self.placement(), before)
        await self.advance(81)
        self.assert_counts([25, 25, 25, 25])
        await self.checkpoint("four-workers-restored")
        stable = self.placement()
        await self.advance(10 * 60)
        self.assertEqual(self.placement(), stable)
        await self.checkpoint("stable-after-10-minutes")

    async def test_tc05_short_network_interruption(self):
        """TC05: a 10-second heartbeat outage does not move any camera."""
        before = self.placement()
        await self.checkpoint("before")
        self.workers["AI-04"]["contact"] = False
        await self.advance(10)
        self.workers["AI-04"]["contact"] = True
        await self.advance(70)
        self.assertEqual(self.placement(), before)
        await self.checkpoint("after-contact-restored")

    async def test_tc06_network_partition_expires_old_authority(self):
        """TC06: a live but isolated worker loses authority before replacement receives it."""
        self.workers["AI-04"]["contact"] = False
        await self.checkpoint("before-partition")
        await self.advance(65)
        self.assert_counts([34, 33, 33, 0])
        self.assertTrue(all(row["lease_expires_at"] - 1 <= self.now
                            for row in self.workers["AI-04"]["assignments"].values()))
        await self.checkpoint("after-partition")

    async def test_tc11_readiness_failure_never_releases_cameras(self):
        """TC11: ready=false and recovery flapping do not release valid claims."""
        before = self.placement()
        await self.checkpoint("before")
        for ready in (False, True, False, True, False):
            self.workers["AI-01"]["ready"] = ready
            await self.advance(60)
            self.assertEqual(self.placement(), before)
        await self.checkpoint("after-runtime-failures")

    async def test_tc12_model_routes_survive_repeated_failover(self):
        """TC12: five fixed model routes survive moving cameras between workers."""
        for wid in ("AI-04", "AI-03"):
            self.workers[wid]["running"] = False
            await self.advance(65)
            await self.checkpoint(f"after-{wid}-stopped")
        for wid in ("AI-03", "AI-04"):
            await self.register(wid)
            await self.advance(90)
        self.assert_counts([25, 25, 25, 25])
        self.assert_authority_and_routes()
        await self.checkpoint("all-routes-restored")

    async def test_tc13_two_workers_stop(self):
        """TC13: 25/25/25/25 -> 50/50 -> 25/25/25/25."""
        for wid in ("AI-03", "AI-04"):
            self.workers[wid]["running"] = False
        await self.advance(65)
        self.assert_counts([50, 50, 0, 0])
        await self.checkpoint("two-survivors")
        for wid in ("AI-03", "AI-04"):
            await self.register(wid)
        await self.advance(90)
        self.assert_counts([25, 25, 25, 25])
        await self.checkpoint("four-restored")

    async def test_tc14_master_restart_preserves_generation(self):
        """TC14: private master restart preserves boot state and increases every epoch."""
        before = self.placement()
        await self.checkpoint("before-master-restart")
        await self.stop_master()
        await self.start_master()
        await self.advance(59)
        self.assertTrue(all(row["owner_worker_id"] is None for row in self.runtime.repo.rows.values()))
        await self.advance(11)
        self.assert_counts([25, 25, 25, 25])
        self.assertTrue(all(epoch > before[cid][1] for cid, (_, epoch) in self.placement().items()))
        await self.checkpoint("after-master-restart")

    async def test_restart_120_cameras_repeated_and_claims_visible(self):
        """Four workers, 60s lease. Re-register via HTTP 409 after each restart."""
        await self.stop_master()
        self.cameras = self.make_catalog(120)
        for cycle in range(3):
            if cycle:
                await self.stop_master()
            await self.start_master()
            await self.advance(59)
            self.assertTrue(all(r["owner_worker_id"] is None for r in self.runtime.repo.rows.values()))
            await self.advance(12)
            self.assert_counts([30] * 4)
            state = await self.runtime.state()
            self.assertEqual([w["confirmed_count"] for w in state["workers"]], [30] * 4)
            wid = self.worker_ids[-1]
            claims = list(self.workers[wid]["assignments"].values())[:20]
            await self.client.post("/cluster/heartbeat", json={"worker_id": wid, "ready": True, "cameras": [
                {"camera_id": a["camera_id"], "assignment_epoch": a["assignment_epoch"]} for a in claims]})
            worker = next(w for w in (await self.runtime.state())["workers"] if w["worker_id"] == wid)
            self.assertEqual((worker["assigned_count"], worker["confirmed_count"]), (30, 20))
            self.assertEqual(len(worker["missing_claims"]), 10)
            await self.advance(6)
            self.assertEqual(sum(w["confirmed_count"] for w in (await self.runtime.state())["workers"]), 120)
            await self.checkpoint(f"restart-120-{cycle}")

    async def test_tc15_uneven_and_small_catalogs(self):
        """TC15: 101 cameras -> 26/25/25/25; three cameras -> 1/1/1/0."""
        for count, expected in ((101, [26, 25, 25, 25]), (3, [1, 1, 1, 0])):
            await self.stop_master()
            self.cameras = self.make_catalog(count)
            await self.start_master()
            for wid in self.worker_ids:
                await self.register(wid)
            await self.advance(70)
            self.assert_counts(expected)
            await self.checkpoint(f"{count}-cameras")


if __name__ == "__main__":
    unittest.main(verbosity=2)
