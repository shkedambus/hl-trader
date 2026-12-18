from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from hl_trader.domain.round_trips import Direction


@dataclass(frozen=True)
class Position:
    coin: str
    direction: Direction
    size: Decimal
    notional: Decimal
    leverage: Decimal
    entry_px: Decimal | None


class Change(StrEnum):
    OPEN = "open"
    INCREASE = "increase"
    DECREASE = "decrease"
    REVERSE = "reverse"
    CLOSE = "close"


def changes(
    previous: dict[str, Position], current: dict[str, Position]
) -> list[tuple[Change, Position]]:
    events: list[tuple[Change, Position]] = []
    for coin in sorted(previous.keys() | current.keys()):
        if coin not in current:
            events.append((Change.CLOSE, previous[coin]))
            continue
        after = current[coin]
        before = previous.get(coin)
        if before is None:
            events.append((Change.OPEN, after))
        elif before.direction != after.direction:
            events.append((Change.REVERSE, after))
        elif before.size < after.size:
            events.append((Change.INCREASE, after))
        elif before.size > after.size:
            events.append((Change.DECREASE, after))
    return events
