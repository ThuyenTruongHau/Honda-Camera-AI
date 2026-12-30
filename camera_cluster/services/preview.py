"""One live JPEG per requested camera. All state belongs to the Master event loop."""
from dataclasses import dataclass, field
from collections import deque
import secrets


@dataclass
class Channel:
    slot: int
    layers: str
    viewers: int = 0
    owner: tuple | None = None
    ticket: str = ""
    valid_until: float = 0
    jpeg: bytes | None = None
    captured_at: float = 0
    received_at: float = 0
    times: deque = field(default_factory=lambda: deque(maxlen=30))

    def invalidate(self):
        self.owner = None
        self.ticket = ""
        self.valid_until = self.captured_at = self.received_at = 0
        self.jpeg = None
        self.times.clear()

    def fps(self):
        if len(self.times) < 2 or self.times[-1] <= self.times[0]:
            return 0
        return round((len(self.times) - 1) / (self.times[-1] - self.times[0]), 1)


class PreviewHub:
    def __init__(self, settings):
        self.settings = settings
        self.channels = {}

    def subscribe(self, cid, layers):
        if cid not in self.channels:
            slots = set(range(self.settings.cluster_preview_max_cameras))
            slots.difference_update(ch.slot for ch in self.channels.values())
            if not slots:
                return None
            self.channels[cid] = Channel(min(slots), layers)
        channel = self.channels[cid]
        channel.viewers += 1
        return channel

    def unsubscribe(self, cid, channel):
        channel.viewers -= 1
        if not channel.viewers and self.channels.get(cid) is channel:
            del self.channels[cid]

    def invalidate(self, cid):
        if cid in self.channels:
            self.channels[cid].invalidate()

    def requests(self, assignments, now):
        result = []
        for a in assignments:
            cid = a["camera_id"]
            ch = self.channels.get(cid)
            if not ch:
                continue
            owner = (a["owner_worker_id"], a["assignment_epoch"])
            if ch.owner != owner or ch.valid_until <= now:
                ch.invalidate()
                ch.owner = owner
                ch.ticket = secrets.token_hex(16)
            ch.valid_until = min(a["lease_expires_at"], now + self.settings.cluster_preview_timeout)
            result.append(dict(camera_id=cid, assignment_epoch=owner[1], slot=ch.slot,
                               ticket=ch.ticket, ttl_seconds=ch.valid_until - now, layers=ch.layers,
                               max_fps=self.settings.cluster_preview_max_fps,
                               jpeg_quality=self.settings.cluster_preview_jpeg_quality))
        return result

    def receive(self, cid, owner, ticket, captured_at, jpeg, now):
        ch = self.channels.get(cid)
        if (not ch or not ch.ticket or ch.owner != owner or ch.valid_until <= now
                or not secrets.compare_digest(ch.ticket, ticket)
                or not -1 <= now - captured_at <= self.settings.cluster_preview_max_age
                or captured_at <= ch.captured_at):
            return False
        ch.jpeg, ch.captured_at, ch.received_at = jpeg, captured_at, now
        ch.times.append(now)
        return True

    def latest(self, cid, now):
        ch = self.channels.get(cid)
        if ch and ch.valid_until > now and now - ch.captured_at <= self.settings.cluster_preview_max_age:
            return ch.jpeg
        return None
