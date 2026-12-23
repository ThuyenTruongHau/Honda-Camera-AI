"""AI cluster lifecycle; only current assignments may publish camera snapshots."""
import asyncio
import multiprocessing as mp
import queue
import time
import logging
import json
import httpx
from core.worker_lock import WorkerLock
from core.model_catalog import load_model_catalog
from schemas.cluster import AssignmentResponse
from schemas.detection import build_logic_payload
from services.cluster_capture import capture_process, owns
from services.cluster_detector import detector_process
from shared.diagnostics import camera_summary

logger = logging.getLogger("camera_ai_service")


def lease_deadline(request_started, server_time, expires_at, margin):
    # Request start, not response receipt: delayed replies cannot extend a lease.
    return request_started + max(0.0, expires_at - server_time - margin)


class ClusterAIService:
    def __init__(self, settings):
        self.settings = settings
        self.worker_id = settings.worker_id
        self.worker_lock = WorkerLock(self.worker_id)
        # Control requests stay sequential; data delivery never holds this lock.
        self.http_lock = asyncio.Lock()
        self.ctx = mp.get_context("spawn")
        self.manager = None
        self.processes, self.commands, self.events = [], [], []
        self.sending = set()
        self.assignments, self.stopping, self.rejected = {}, {}, {}
        self.sent, self.tasks = {}, []
        self.running = False
        self.registered = False
        self.client = None
        self.data_client = None
        self.detector = None
        self.health = {}
        self.last_control_ok = None
        self.last_delivery_ok = None
        self.control_error = None
        self.delivery_error = None
        self.last_delivery_log = 0.0

    async def start(self):
        self.worker_lock.open()
        try:
            await self._start()
        except BaseException:
            await self.stop()
            raise

    async def _start(self):
        self.config = self.settings.model_dump()
        self.config["models"] = load_model_catalog(self.config)
        self.manager = self.ctx.Manager()
        self.authority, self.frames, self.results = [self.manager.dict() for _ in range(3)]
        self.health = self.manager.dict()
        self.camera_health = self.manager.dict()
        self.stop_detector = self.ctx.Event()
        self.client = httpx.AsyncClient(base_url=self.settings.cluster_url.rstrip("/"),
                                      timeout=self.settings.cluster_http_timeout)
        if self.settings.ai_data_url:
            self.data_client = httpx.AsyncClient(
                timeout=self.settings.cluster_http_timeout)
        self.running = True
        for _ in range(self.settings.num_process):
            self._spawn_capture()
        self._spawn_detector()
        self.tasks = [asyncio.create_task(self._control_loop()), asyncio.create_task(self._report_loop()),
                      asyncio.create_task(self._watchdog_loop()), asyncio.create_task(self._diagnostics_loop())]
        logger.info("CLUSTER_STARTED worker_id=%s capture_processes=%s delivery_enabled=%s", self.worker_id, len(self.processes), bool(self.data_client))

    def diagnostics(self):
        summary = camera_summary(list(self.assignments.values()), self.camera_health, self.results,
                                 self.settings.cluster_max_frame_age)
        models = dict(self.health.get("models", {}))
        for camera in summary["cameras"]:
            cid = camera["camera_id"]
            camera["last_delivered_frame_at"] = self.sent.get((cid, camera["assignment_epoch"]))
            camera["authorized"] = owns(self.authority, cid, camera["assignment_epoch"])
            model = models.get(camera.get("model_id", "default"))
            if model is not None:
                camera["model_state"] = model["state"]
                if model["state"] != "ready":
                    camera["detecting"] = False
            if cid in self.stopping or not camera["authorized"]:
                camera.update(connected=False, detecting=False, status="STOPPING")
        summary["connected"] = sum(c["connected"] for c in summary["cameras"])
        summary["detecting"] = sum(c["detecting"] for c in summary["cameras"])
        summary["all_connected"] = bool(summary["expected"]) and summary["connected"] == summary["expected"]
        summary["all_detecting"] = bool(summary["expected"]) and summary["detecting"] == summary["expected"]
        return {"scope": "assigned_to_this_worker", "worker_id": self.worker_id,
                "runtime_ready": self.ready(), "registered": self.registered, "models": models,
                "last_control_ok": self.last_control_ok, "control_error": self.control_error,
                "delivery_enabled": bool(self.data_client), "last_delivery_ok": self.last_delivery_ok,
                "delivery_error": self.delivery_error, **summary}

    async def _diagnostics_loop(self):
        while self.running:
            report = self.diagnostics()
            cameras = report.pop("cameras")
            report["problem_cameras"] = [{"camera_id": c["camera_id"], "status": c.get("status", "WAITING"),
                                           "connected": c["connected"], "detecting": c["detecting"]}
                                          for c in cameras if not c["connected"] or not c["detecting"]]
            logger.info("CAMERA_SUMMARY %s", json.dumps(report))
            await asyncio.sleep(self.settings.camera_summary_interval)

    def _spawn_capture(self, index=None):
        commands, events = self.ctx.Queue(), self.ctx.Queue()
        process = self.ctx.Process(target=capture_process,
                                   args=(commands, events, self.authority, self.frames, self.config, self.camera_health), daemon=True)
        process.start()
        if index is None:
            self.processes.append(process)
            self.commands.append(commands)
            self.events.append(events)
        else:
            for old_queue in (self.commands[index], self.events[index]):
                old_queue.cancel_join_thread()
                old_queue.close()
            self.events[index] = events
            self.processes[index], self.commands[index] = process, commands

    def _spawn_detector(self):
        self.health.update(ready=False, initialized=False, error=False, busy_since=0.0,
                           loading_since=0.0, loading_model_id="", models={}, error_type="", error_message="")
        self.model_started = time.monotonic()
        self.detector = self.ctx.Process(target=detector_process,
                                         args=(self.authority, self.frames, self.results, self.health, self.stop_detector, self.config), daemon=True)
        self.detector.start()

    def ready(self):
        busy = self.health.get("busy_since", 0) if self.running else 0
        progressing = not busy or time.monotonic() - busy <= self.settings.cluster_inference_timeout
        return bool(self.running and self.detector and self.detector.is_alive() and self.health.get("ready") and
                    progressing and all(p.is_alive() for p in self.processes) and all(not task.done() for task in self.tasks))

    def _stop_camera(self, cid):
        record = self.assignments.get(cid)
        self.authority.pop(cid, None)
        if not record:
            return
        key = (cid, record["assignment_epoch"])
        self.frames.pop(key, None)
        self.results.pop(key, None)
        if cid not in self.stopping:
            logger.info("CAMERA_STOP_REQUESTED camera_id=%s epoch=%s", cid, record["assignment_epoch"])
            self.stopping[cid] = time.monotonic()
            self.commands[record["process"]].put({"action": "STOP", "assignment": record})

    def _process_layout(self, response):
        # Include OFF groups so toggling a group cannot change anyone else's slots.
        groups = sorted(set(response.capture_groups) or {str(a.group_id) for a in response.assignments})
        if not groups:
            return {}
        size = len(self.processes)
        configured = self.settings.capture_group_processes
        if size < len(groups) or (configured and set(configured) != set(groups)):
            raise ValueError("Check NUM_PROCESS and CAPTURE_GROUP_PROCESSES against the master catalog")
        layout = {}
        start = 0
        for i, gid in enumerate(groups):
            count = configured.get(gid, size // len(groups) + (i < size % len(groups)))
            layout[gid] = range(start, start + count)
            start += count
        return layout

    def _capture_inventory(self):
        # Never read the full video frames for a heartbeat.
        health = self.camera_health.copy()
        results = self.results.copy()
        summary = camera_summary(list(self.assignments.values()), health, results,
                                 self.settings.cluster_max_frame_age)
        entries = {}
        for c in summary["cameras"]:
            cid, epoch = c["camera_id"], c["assignment_epoch"]
            stopping = cid in self.stopping
            entries[cid, epoch] = dict(camera_id=cid, assignment_epoch=epoch, stopping=stopping,
                                       connected=c["connected"] and not stopping,
                                       detecting=c["detecting"] and not stopping,
                                       failed=c.get("status") in ("ERROR", "OPEN_FAILED", "READ_FAILED"))
        for cid, epoch in self.sending:
            entries.setdefault((cid, epoch), dict(camera_id=cid, assignment_epoch=epoch, stopping=True))
        return list(entries.values())

    async def reconcile(self, response, started):
        if response.worker_id != self.worker_id or any(a.owner_worker_id != self.worker_id for a in response.assignments):
            raise ValueError("Assignments belong to another worker")
        layout = self._process_layout(response)
        desired = {a.camera_id: a for a in response.assignments}
        for cid, new in desired.items():
            current = self.assignments.get(cid)
            if (current and new.assignment_epoch == current["assignment_epoch"]
                    and (new.model_id != current.get("model_id", "default")
                         or new.inference_group_id != current.get("inference_group_id", "")
                         or str(new.group_id) != str(current.get("group_id", 0)))):
                raise ValueError("Changing camera model/group requires a new assignment epoch")
        for cid, current in list(self.assignments.items()):
            new = desired.get(cid)
            if not new or new.assignment_epoch != current["assignment_epoch"]:
                self._stop_camera(cid)
        for cid, assignment in desired.items():
            if self.rejected.get(cid, 0) >= assignment.assignment_epoch:
                continue
            deadline = lease_deadline(started, response.server_time, assignment.lease_expires_at, self.settings.cluster_lease_margin)
            if deadline <= time.monotonic() or cid in self.stopping:
                continue
            self.authority[cid] = {"epoch": assignment.assignment_epoch, "deadline": deadline,
                                   "model_id": assignment.model_id}
            if cid not in self.assignments:
                counts = [sum(r["process"] == i for r in self.assignments.values()) for i in range(len(self.processes))]
                slots = layout[str(assignment.group_id)]
                if any(r["process"] in slots and str(r.get("group_id", 0)) != str(assignment.group_id)
                       for r in self.assignments.values()):
                    # An old session is draining after a master/catalog change.
                    self.authority.pop(cid, None)
                    continue
                index = min(slots, key=lambda i: counts[i])
                record = assignment.model_dump()
                record["process"] = index
                self.assignments[cid] = record
                logger.info("CAMERA_ASSIGNED camera_id=%s camera_name=%s epoch=%s process=%s roi_count=%s inference_group_id=%s model_id=%s", cid, record.get("camera_name"), record["assignment_epoch"], index, len(record["roi"]), record["inference_group_id"], record["model_id"])
                if not record["roi"]:
                    logger.warning("CAMERA_NO_ROI camera_id=%s; detection cannot produce point labels", cid)
                self.commands[index].put({"action": "START", "assignment": record})

    async def _control_loop(self):
        interval = self.settings.cluster_heartbeat_interval
        while self.running:
            try:
                # One HTTP request at a time, with its response applied before the next.
                async with self.http_lock:
                    if not self.registered:
                        for cid in list(self.assignments):
                            self._stop_camera(cid)
                        reply = await self.client.post("/cluster/register", json={"worker_id": self.worker_id})
                        reply.raise_for_status()
                        self.registered = True
                        logger.info("CLUSTER_REGISTERED worker_id=%s", self.worker_id)
                    claims = [{"camera_id": cid, "assignment_epoch": record["assignment_epoch"]}
                              for cid, record in self.assignments.items()
                              if owns(self.authority, cid, record["assignment_epoch"]) and cid not in self.stopping]
                    started = time.monotonic()
                    reply = await self.client.post("/cluster/heartbeat", json={
                        "worker_id": self.worker_id, "ready": self.ready(), "cameras": claims,
                        "captures": self._capture_inventory()})
                    if reply.status_code == 409:
                        self.registered = False
                    reply.raise_for_status()
                    response = AssignmentResponse.model_validate(reply.json())
                    await self.reconcile(response, started)
                    if self.control_error:
                        logger.info("CLUSTER_CONTROL_RECOVERED worker_id=%s", self.worker_id)
                    self.last_control_ok = time.time()
                    self.control_error = None
                    interval = response.heartbeat_interval
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Watchdog expires permissions independently of HTTP completion.
                self.control_error = {"error_type": type(exc).__name__,
                                      "http_status": getattr(getattr(exc, "response", None), "status_code", None)}
                logger.warning("CLUSTER_CONTROL_FAILED worker_id=%s error=%s", self.worker_id, self.control_error)
            await asyncio.sleep(interval)

    async def _report_loop(self):
        while self.running:
            try:
                if not self.data_client:
                    await asyncio.sleep(self.settings.cluster_report_interval)
                    continue
                items = []
                for key, result in list(self.results.items()):
                    if not owns(self.authority, *key) or time.time() - result["captured_at"] > self.settings.cluster_max_frame_age:
                        self.results.pop(key, None)
                        continue
                    if self.sent.get(key, 0) < result["captured_at"]:
                        items.append(result)
                for offset in range(0, len(items), self.settings.cluster_report_batch_size):
                    if not self.registered:
                        continue
                    batch = [item for item in items[offset:offset + self.settings.cluster_report_batch_size]
                             if owns(self.authority, item["camera_id"], item["assignment_epoch"])
                             and time.time() - item["captured_at"] <= self.settings.cluster_max_frame_age]
                    if not batch:
                        continue
                    pending = {(item["camera_id"], item["assignment_epoch"]): item["captured_at"]
                               for item in batch}
                    payload = build_logic_payload(self.worker_id, batch)
                    if not payload:
                        continue
                    self.sending.update(pending)
                    try:
                        reply = await self.data_client.post(self.settings.ai_data_url, json=payload)
                    finally:
                        self.sending.difference_update(pending)
                    reply.raise_for_status()
                    response = reply.json()
                    acknowledgements = response.get("results")
                    if acknowledgements is None:
                        if response.get("status") != "success":
                            raise ValueError("Unexpected AI data acknowledgement")
                        # Also support the simple success response in the point contract.
                        acknowledgements = [dict(camera_id=item["camera_id"],
                                                 assignment_epoch=item["assignment_epoch"],
                                                 status="accepted")
                                            for item in batch]
                    rejected = []
                    for result in acknowledgements:
                        key = (result["camera_id"], result["assignment_epoch"])
                        if key not in pending:
                            raise ValueError("Acknowledgement does not match the submitted cameras")
                        if result["status"] in ("wrong_assignment", "expired", "invalid_config"):
                            rejected.append({"camera_id": key[0], "status": result["status"]})
                            logger.warning("AI_DATA_REJECTED camera_id=%s epoch=%s status=%s", key[0], key[1], result["status"])
                            current = self.assignments.get(key[0])
                            if current and current["assignment_epoch"] == key[1]:
                                self._stop_camera(key[0])
                        elif owns(self.authority, *key):
                            self.sent[key] = max(self.sent.get(key, 0), pending[key])
                    if rejected:
                        self.delivery_error = {"error_type": "AcknowledgementRejected", "cameras": rejected}
                        continue
                    self.last_delivery_ok = time.time()
                    self.delivery_error = None
                    if time.monotonic() - self.last_delivery_log >= self.settings.detection_log_interval:
                        logger.info("AI_DATA_DELIVERED http_status=%s cameras=%s points=%s", reply.status_code, len(batch), len(payload))
                        self.last_delivery_log = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.delivery_error = {"error_type": type(exc).__name__,
                                       "http_status": getattr(getattr(exc, "response", None), "status_code", None)}
                logger.warning("AI_DATA_DELIVERY_FAILED error=%s; waiting for the next report cycle", self.delivery_error)
            await asyncio.sleep(self.settings.cluster_report_interval)

    async def _watchdog_loop(self):
        while self.running:
            now = time.monotonic()
            for cid, record in list(self.assignments.items()):
                if not owns(self.authority, cid, record["assignment_epoch"]):
                    self._stop_camera(cid)
            for events in self.events:
                while True:
                    try:
                        event = events.get_nowait()
                    except queue.Empty:
                        break
                    cid, epoch = event["camera_id"], event["assignment_epoch"]
                    current = self.assignments.get(cid)
                    if current and current["assignment_epoch"] == epoch:
                        if cid in self.stopping or not owns(self.authority, cid, epoch):
                            self._forget(cid)
                            self.rejected[cid] = max(self.rejected.get(cid, 0), epoch)
                        else:
                            # A capture thread can fail independently of ownership.
                            self._restart_camera(current)
            for index, process in enumerate(self.processes):
                stuck = any(now - start > self.settings.cluster_camera_stop_timeout and self.assignments[cid]["process"] == index
                            for cid, start in self.stopping.items() if cid in self.assignments)
                if not process.is_alive() or stuck:
                    logger.error("CAPTURE_PROCESS_RESTART index=%s exitcode=%s stuck=%s", index, process.exitcode, stuck)
                    if process.is_alive():
                        process.terminate()
                    await asyncio.to_thread(process.join, 3)
                    if process.is_alive():
                        continue
                    self._spawn_capture(index)
                    for cid, record in list(self.assignments.items()):
                        if record["process"] != index:
                            continue
                        epoch = record["assignment_epoch"]
                        if cid in self.stopping or not owns(self.authority, cid, epoch):
                            self.rejected[cid] = max(self.rejected.get(cid, 0), epoch)
                            self._forget(cid)
                        else:
                            self._restart_camera(record)
            busy = self.health.get("busy_since", 0)
            initialized = self.health.get("initialized", self.health.get("ready", False))
            loading_since = self.health.get("loading_since", 0)
            model_timeout = ((not initialized and now - self.model_started > self.settings.cluster_model_start_timeout)
                             or bool(loading_since and now - loading_since > self.settings.cluster_model_start_timeout))
            if not self.detector.is_alive() or model_timeout or (busy and now - busy > self.settings.cluster_inference_timeout):
                logger.error("DETECTOR_RESTART exitcode=%s model_timeout=%s busy_seconds=%s error_type=%s", self.detector.exitcode, model_timeout, now - busy if busy else 0, self.health.get("error_type"))
                self.health["ready"] = False
                if self.detector.is_alive():
                    self.detector.terminate()
                await asyncio.to_thread(self.detector.join, 3)
                if not self.detector.is_alive():
                    await asyncio.sleep(self.settings.cluster_process_restart_delay)
                    self._spawn_detector()
            await asyncio.sleep(0.1)

    def _restart_camera(self, record):
        cid, epoch = record["camera_id"], record["assignment_epoch"]
        key = (cid, epoch)
        self.frames.pop(key, None)
        self.results.pop(key, None)
        self.camera_health.pop(key, None)
        self.commands[record["process"]].put({"action": "START", "assignment": record})
        logger.info("CAMERA_CAPTURE_RESTART camera_id=%s epoch=%s", cid, epoch)

    def _forget(self, cid):
        self.authority.pop(cid, None)
        record = self.assignments.pop(cid, None)
        self.stopping.pop(cid, None)
        if record:
            key = (cid, record["assignment_epoch"])
            self.frames.pop(key, None)
            self.results.pop(key, None)
            self.sent.pop(key, None)
            self.camera_health.pop(key, None)

    async def stop(self):
        try:
            await self._stop()
        finally:
            self.worker_lock.close()

    async def _stop(self):
        self.running = False
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.manager:
            self.authority.clear()
            self.stop_detector.set()
            for commands in self.commands:
                commands.put({"action": "SHUTDOWN"})
            for process in self.processes + ([self.detector] if self.detector else []):
                await asyncio.to_thread(process.join, 2)
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join, 3)
            for commands in self.commands + self.events:
                commands.cancel_join_thread()
                commands.close()
            self.manager.shutdown()
            self.manager = None
        if self.client:
            await self.client.aclose()
            self.client = None
        if self.data_client:
            await self.data_client.aclose()
            self.data_client = None
        self.tasks.clear()
