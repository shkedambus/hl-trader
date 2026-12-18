from decimal import Decimal

from hl_trader.domain.positions import Position
from hl_trader.domain.round_trips import Direction
from hl_trader.hl.parsing import as_decimal, require_json_array, require_json_object


def _number(value: object, field: str) -> Decimal:
    number = as_decimal(value)
    if number is None or not number.is_finite():
        raise ValueError(f"invalid position {field}")
    return number


def parse_positions(response: object) -> dict[str, Position]:
    """Reject the entire snapshot on malformed rows to avoid spurious close events."""
    state = require_json_object(response, field="clearinghouseState")
    positions: dict[str, Position] = {}
    for item in require_json_array(state.get("assetPositions"), field="assetPositions"):
        wrapper = require_json_object(item, field="assetPositions entry")
        row = require_json_object(wrapper.get("position"), field="position")
        size = _number(row.get("szi"), "szi")
        if size == 0:
            continue
        coin = row.get("coin")
        if not isinstance(coin, str) or not coin or coin in positions:
            raise ValueError("invalid or duplicate position coin")
        leverage = require_json_object(row.get("leverage"), field="leverage")
        entry = row.get("entryPx")
        positions[coin] = Position(
            coin=coin,
            direction=Direction.LONG if size > 0 else Direction.SHORT,
            size=abs(size),
            notional=_number(row.get("positionValue"), "positionValue"),
            leverage=_number(leverage.get("value"), "leverage"),
            entry_px=None if entry is None else _number(entry, "entryPx"),
        )
    return positions
