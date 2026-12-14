import asyncio
import time
from contextlib import asynccontextmanager

import httpx

from core.config import settings
from services.POS_manager import pos_manager
from services.Task_manager import task_service
from shared.logger import get_logger


logger = get_logger("logic_service")
MAX_RETRIES = 3


class XTOrderQueue:
    def __init__(self, log):
        self._queue = asyncio.Queue()
        self._stopping = False
        self._log = log

    def enqueue_task(self, payload, tracked):
        if self._stopping:
            return False

        self._queue.put_nowait((payload, tracked, time.monotonic()))
        return True

    async def _send_orders(self):
        while True:
            payload, tracked, queued_at = await self._queue.get()
            order_id = payload["orderId"]
            group_id, source = tracked["position_group"], tracked["position"]
            device_code = tracked.get("device_code")
            try:
                attempted = not self._stopping
                accepted = False
                if attempted:
                    self._log.info("XT DEQUEUED order=%s wait_ms=%.0f",
                                   order_id, (time.monotonic() - queued_at) * 1000)
                    try:
                        accepted = await add_task(payload, log=self._log)
                    except Exception:
                        self._log.exception("XT SEND_ERROR order=%s", order_id)

                if accepted:
                    await task_service.track_for_task(order_id, tracked)
                    self._log.info("XT RESULT order=%s source=%s blocked=true held_amr=%s",
                                   order_id, source, device_code)
                else:
                    await pos_manager.un_block_point(source, group_id)
                    if task_service.xt_robot_orders.get(device_code) == order_id:
                        task_service.xt_robot_orders.pop(device_code)
                    if attempted:
                        await pos_manager.mark_failed(source, group_id)
                    self._log.info("XT RESULT order=%s source=%s send_failed=%s released_amr=%s",
                                   order_id, source, attempted, device_code)
            except Exception:
                self._log.exception("XT RESULT_ERROR order=%s source=%s", order_id, source)
            finally:
                self._queue.task_done()

    @asynccontextmanager
    async def run(self):
        worker = asyncio.create_task(self._send_orders())
        try:
            yield self
        finally:
            self._stopping = True
            try:
                await self._queue.join()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


async def add_task(payload, *, log=logger):
    url = f"http://{settings.ics_host}:7000/ics/taskOrder/addTask"
    order_id = payload["orderId"]
    log.info("Gui lenh RCS order=%s payload=%s", order_id, payload)

    for attempt in range(1, MAX_RETRIES + 1):
        started_at = time.monotonic()
        log.info("XT inzone SEND_START order=%s attempt=%s", order_id, attempt)
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.post(
                    url, json=payload, headers={"Accept-Language": "en-US"}
                )
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError) as error:
            log.warning("XT SEND_END order=%s attempt=%s elapsed_ms=%.0f error=%s",
                        order_id, attempt, (time.monotonic() - started_at) * 1000, error)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(1)
        else:
            log.info("XT inzone SEND_END order=%s attempt=%s elapsed_ms=%.0f response=%s",
                     order_id, attempt, (time.monotonic() - started_at) * 1000, result)
            if isinstance(result, dict) and str(result.get("code")) in ("1000", "2106"):
                return True
            log.error("RCS tu choi lenh order=%s response=%s", order_id, result)
            return False

    log.error("Gui RCS that bai order=%s", order_id)
    return False
