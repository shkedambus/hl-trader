from datetime import datetime, timedelta, timezone

import pytest
from psycopg import Connection

from hl_trader.domain.methodology import Methodology
from hl_trader.ingest.positions import parse_positions
from hl_trader.storage.positions import record_positions
from hl_trader.storage.selection import save_scan
from hl_trader.tracking import poll
from tests.candidates import candidate
from tests.unit.factories import strong_trader


def state(size: int, price: int = 100) -> dict[str, object]:
    position = {
        "coin": "ETH",
        "szi": str(size),
        "positionValue": str(abs(size) * price),
        "leverage": {"value": 3},
        "entryPx": "100",
    }
    return {"assetPositions": [{"position": position}] if size else []}


class Exchange:
    def __init__(self) -> None:
        self.response: object = state(0)
        self.requests: list[str] = []

    async def clearinghouse_state(self, address: str) -> object:
        self.requests.append(address)
        return self.response


async def test_tc_9_1_five_changes_and_no_events_for_mark_price(connection: Connection) -> None:
    exchange = Exchange()
    at = datetime.now(timezone.utc)
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, Methodology(), at)
    for size, price in [(0, 100), (1, 100), (1, 110), (2, 100), (1, 100), (-1, 100), (0, 100)]:
        exchange.response = state(size, price)
        await poll(connection, exchange)
        assert await poll(connection, exchange) == 0

    rows = connection.execute(
        """SELECT event_type, payload->>'direction', payload->>'notional', payload->>'leverage',
                  payload->>'coin', address, occurred_at
           FROM events WHERE kind = 'position' ORDER BY id"""
    ).fetchall()
    assert [row[:3] for row in rows] == [
        ("open", "long", "100"),
        ("increase", "long", "200"),
        ("decrease", "long", "100"),
        ("reverse", "short", "100"),
        ("close", "short", "100"),
    ]
    assert all(row[3:6] == ("3", "ETH", "a") and row[6] >= at for row in rows)
    assert exchange.requests == ["a"] * 14


def test_bad_or_delayed_snapshot_cannot_close_a_position(connection: Connection) -> None:
    at = datetime.now(timezone.utc)
    assert record_positions(connection, "a", parse_positions(state(2)), at) == 0
    with pytest.raises(ValueError):
        parse_positions({"assetPositions": [{"position": {"szi": "NaN"}}]})
    assert record_positions(connection, "a", {}, at - timedelta(seconds=5)) == 0
    assert connection.execute("SELECT size FROM positions").fetchone() == (2,)
    assert connection.execute("SELECT count(*) FROM events").fetchone() == (0,)


async def test_rejoining_starts_a_fresh_baseline(connection: Connection) -> None:
    exchange = Exchange()
    at = datetime.now(timezone.utc)
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, Methodology(), at)
    exchange.response = state(1)
    assert await poll(connection, exchange) == 0
    save_scan(
        connection,
        [candidate("b")],
        {"b": strong_trader(round_trips=0)},
        Methodology(),
        at + timedelta(seconds=1),
    )
    exchange.response = state(0)
    assert await poll(connection, exchange) == 0
    assert exchange.requests == ["a"]
    save_scan(
        connection,
        [candidate("a")],
        {"a": strong_trader()},
        Methodology(),
        at + timedelta(seconds=2),
    )
    assert await poll(connection, exchange) == 0


async def test_failed_account_does_not_block_the_rest(connection: Connection) -> None:
    class PartialExchange:
        async def clearinghouse_state(self, address: str) -> object:
            return {} if address == "a" else state(2)

    candidates = [candidate("a"), candidate("b")]
    metrics = {item.address: strong_trader() for item in candidates}
    save_scan(connection, candidates, metrics, Methodology(), datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="assetPositions"):
        await poll(connection, PartialExchange())
    assert connection.execute("SELECT address, size FROM positions").fetchall() == [("b", 2)]
