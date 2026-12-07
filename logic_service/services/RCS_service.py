import asyncio

import httpx

from core.config import settings
from shared.logger import get_logger


logger = get_logger("logic_service")
MAX_RETRIES = 3


async def add_task(payload):
    url = f"http://{settings.ics_host}:7000/ics/taskOrder/addTask"
    order_id = payload["orderId"]
    logger.info("Gui lenh RCS order=%s payload=%s", order_id, payload)

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.post(
                    url, json=payload, headers={"Accept-Language": "en-US"}
                )
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("Gui RCS loi order=%s lan=%s/%s: %s", order_id, attempt, MAX_RETRIES, error)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(1)
        else:
            if isinstance(result, dict) and str(result.get("code")) in ("1000", "2106"):
                logger.info("RCS nhan lenh order=%s response=%s", order_id, result)
                return True
            logger.error("RCS tu choi lenh order=%s response=%s", order_id, result)
            return False

    logger.error("Gui RCS that bai order=%s", order_id)
    return False
