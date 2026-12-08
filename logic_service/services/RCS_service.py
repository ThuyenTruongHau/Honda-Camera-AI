import asyncio
import time

import httpx

from core.config import settings
from shared.logger import get_logger


logger = get_logger("logic_service")
MAX_RETRIES = 3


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
