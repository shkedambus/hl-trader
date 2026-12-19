from datetime import datetime

from psycopg import Connection
from psycopg.types.json import Jsonb

from hl_trader.domain.positions import Change, Position, changes
from hl_trader.domain.round_trips import Direction


def _previous(connection: Connection, address: str) -> dict[str, Position]:
    rows = connection.execute(
        """SELECT coin, direction, size, notional, leverage, entry_px
           FROM positions WHERE address = %s""",
        (address,),
    )
    return {
        coin: Position(coin, Direction(direction), size, notional, leverage, entry)
        for coin, direction, size, notional, leverage, entry in rows
    }


def _write_baseline(
    connection: Connection, address: str, current: dict[str, Position], at: datetime
) -> None:
    connection.execute("DELETE FROM positions WHERE address = %s", (address,))
    for item in current.values():
        connection.execute(
            """INSERT INTO positions
               (address, coin, direction, size, notional, leverage, entry_px, observed_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                address,
                item.coin,
                item.direction.value,
                item.size,
                item.notional,
                item.leverage,
                item.entry_px,
                at,
            ),
        )


def _emit(
    connection: Connection, address: str, at: datetime, kind: Change, position: Position
) -> None:
    payload = {
        "coin": position.coin,
        "direction": position.direction.value,
        "size": str(position.size),
        "notional": str(position.notional),
        "leverage": str(position.leverage),
    }
    connection.execute(
        """INSERT INTO events (address, kind, event_type, occurred_at, payload)
           VALUES (%s, 'position', %s, %s, %s)""",
        (address, kind.value, at, Jsonb(payload)),
    )


def record_positions(
    connection: Connection, address: str, current: dict[str, Position], at: datetime
) -> int:
    with connection.transaction():
        first = connection.execute(
            """INSERT INTO position_polls (address, observed_at) VALUES (%s, %s)
               ON CONFLICT DO NOTHING RETURNING address""",
            (address, at),
        ).fetchone()
        events: list[tuple[Change, Position]] = []
        if not first:
            advanced = connection.execute(
                """UPDATE position_polls SET observed_at = %s
                   WHERE address = %s AND observed_at < %s RETURNING address""",
                (at, address, at),
            ).fetchone()
            if not advanced:
                return 0
            events = changes(_previous(connection, address), current)
        for kind, position in events:
            _emit(connection, address, at, kind, position)
        _write_baseline(connection, address, current, at)
        return len(events)
