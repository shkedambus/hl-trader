from datetime import datetime, timezone
from typing import Protocol

import httpx
from psycopg import Connection

from hl_trader.hl.info_client import RateLimitExhausted
from hl_trader.ingest.positions import parse_positions
from hl_trader.storage.metrics import MAX_AGE
from hl_trader.storage.positions import record_positions
from hl_trader.storage.selection import tracked_metric_times


class PositionClient(Protocol):
    async def clearinghouse_state(self, address: str) -> object: ...


async def poll(connection: Connection, client: PositionClient) -> int:
    with connection.transaction():
        tracked = tracked_metric_times(connection)
    count = 0
    failures: list[str] = []
    for address, computed_at in tracked.items():
        now = datetime.now(timezone.utc)
        if now - computed_at > MAX_AGE:
            continue
        try:
            current = parse_positions(await client.clearinghouse_state(address))
        except (ValueError, httpx.HTTPError, RateLimitExhausted) as error:
            failures.append(f"{address}: {error}")
            continue
        count += record_positions(connection, address, current, now)
    if failures:
        raise ValueError("не удалось обновить позиции " + ", ".join(failures))
    return count
