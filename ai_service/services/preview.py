"""Optional tap on inference results. No RTSP, model, or Manager I/O here."""
import asyncio
import json
import logging
import struct
import time
import zlib

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.inference_config import FRAME_SIZE
from shared.diagnostics import box_details, draw_annotations

logger = logging.getLogger("camera_ai_service")
SLOTS = 16
PIXELS = FRAME_SIZE[0] * FRAME_SIZE[1] * 3
HEADER = struct.Struct("<QII")
CAPACITY = HEADER.size + PIXELS + 131072


class Request(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, strict=True)
    camera_id: str
    assignment_epoch: int
    ticket: str = Field(pattern="^[a-f0-9]{32}$")
    slot: int = Field(ge=0, lt=SLOTS)
    layers: str = Field(pattern="^[01]{3}$")
    ttl_seconds: float = Field(gt=0, le=120)
    max_fps: int = Field(ge=1, le=15)
    jpeg_quality: int = Field(ge=20, le=95)


def requests_for(response, started):
    valid = {}
    if isinstance(response.preview_requests, list):
        for raw in response.preview_requests[:SLOTS]:
            try:
                req = Request.model_validate(raw)
            except ValidationError:
                continue
            valid[req.camera_id, req.assignment_epoch] = dict(
                req.model_dump(), deadline=started + req.ttl_seconds,
                offset=response.server_time - time.time())
    return valid


class PreviewWriter:
    """Single producer. Each slot overwrites its previous frame without waiting."""
    def __init__(self, slots):
        self.slots = slots
        self.recent = {}

    def offer(self, item, boxes, names, labels):
        req = item["preview"]
        index = req["slot"]
        now = time.monotonic()
        ticket, last = self.recent.get(index, (None, 0))
        if req["deadline"] <= now or (ticket == req["ticket"] and now - last < 1 / req["max_fps"]):
            return
        self.recent[index] = req["ticket"], now
        frame = item["frame"]
        if frame.shape != (FRAME_SIZE[1], FRAME_SIZE[0], 3) or frame.dtype.name != "uint8":
            return
        metadata = dict(req, captured_at=item["captured_at"] + req["offset"],
                        boxes=box_details(boxes, names), roi=item["roi"], labels=labels)
        info = json.dumps(metadata, ensure_ascii=False, allow_nan=False).encode()
        size = len(info) + PIXELS
        if size + HEADER.size > CAPACITY:
            return
        slot = memoryview(self.slots[index]).cast("B")
        HEADER.pack_into(slot, 0, 0, 0, 0)
        body = slot[HEADER.size:HEADER.size + size]
        body[:len(info)] = info
        body[len(info):] = memoryview(frame).cast("B")
        # monotonic_ns can have a coarse tick on Windows, including on a
        # back-to-back camera switch in the same slot.
        HEADER.pack_into(slot, 0, time.perf_counter_ns(), size, zlib.crc32(body))


def read_slot(buffer, previous):
    view = memoryview(buffer).cast("B")
    header = HEADER.unpack_from(view)
    seq, size, checksum = header
    if not seq or seq == previous or not PIXELS < size <= CAPACITY - HEADER.size:
        return None
    # A detector can be killed during a write. Discard torn reads without locks.
    body = bytes(view[HEADER.size:HEADER.size + size])
    if HEADER.unpack_from(view) != header or zlib.crc32(body) != checksum:
        return None
    return seq, json.loads(body[:-PIXELS]), memoryview(body)[-PIXELS:]


def publish(client, worker_id, meta, pixels):
    import cv2
    import numpy as np
    if time.monotonic() >= meta["deadline"]:
        return
    image = np.frombuffer(pixels, dtype=np.uint8).reshape(FRAME_SIZE[1], FRAME_SIZE[0], 3)
    image = draw_annotations(image, meta["boxes"], meta["roi"], meta["labels"], meta["layers"])
    ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, meta["jpeg_quality"]])
    if ok and time.monotonic() < meta["deadline"]:
        params = {key: meta[key] for key in ("camera_id", "assignment_epoch", "captured_at")}
        client.post("/cluster/preview/frame", params=dict(params, worker_id=worker_id),
                    headers={"Content-Type": "image/jpeg", "X-Preview-Ticket": meta["ticket"]},
                    content=jpeg.tobytes())


def preview_process(slots, progress, url, worker_id):
    previous = [0] * len(slots)
    with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
        while True:
            for i, slot in enumerate(slots):
                progress.value = time.monotonic()
                try:
                    entry = read_slot(slot, previous[i])
                    if entry:
                        previous[i], meta, pixels = entry
                        publish(client, worker_id, meta, pixels)
                except Exception:
                    # No retries or backlogs. The next inference supersedes this frame.
                    continue
            time.sleep(.025)


class PreviewService:
    """Only start the encoder while requested. Keep its failures outside AI readiness."""
    def __init__(self, ctx, url, worker_id):
        self.ctx = ctx
        self.slots = [ctx.RawArray("B", CAPACITY) for _ in range(SLOTS)]
        self.progress = ctx.RawValue("d", 0)
        self.args = self.slots, self.progress, url, worker_id
        self.until = 0
        self.child = None
        self.closing = asyncio.Event()
        self.task = asyncio.create_task(self.run())

    def stop_child(self):
        if self.child is not None:
            if self.child.is_alive():
                self.child.terminate()
            self.child.join(1)
            if not self.child.is_alive():
                self.child.close()
                self.child = None

    def maintain(self):
        now = time.monotonic()
        if self.child and (not self.child.is_alive() or now - self.progress.value > 10 or now >= self.until):
            self.stop_child()
        if self.child is None and now < self.until:
            self.progress.value = now
            child = self.ctx.Process(target=preview_process, args=self.args, daemon=True)
            child.start()
            self.child = child

    async def run(self):
        while not self.closing.is_set():
            try:
                if self.child or time.monotonic() < self.until:
                    await asyncio.to_thread(self.maintain)
            except Exception as exc:
                logger.warning("PREVIEW_RECOVERY error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.closing.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
        await asyncio.to_thread(self.stop_child)

    async def close(self):
        self.closing.set()
        await asyncio.wait_for(asyncio.shield(self.task), timeout=3)
