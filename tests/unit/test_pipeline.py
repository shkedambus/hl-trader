from datetime import datetime, timedelta, timezone

import pytest

from hl_trader.domain.methodology import Methodology
from hl_trader.domain.portfolio import PortfolioMetrics
from hl_trader.domain.style import Style
from hl_trader.domain.trade_metrics import TradeMetrics
from hl_trader.pipeline import collect_metrics, evaluate

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)
ADDRESS = "0x" + "33" * 20
DAY_MS = 86_400_000


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class FakeExchange:
    """Two years of steady growth and 45 profitable two-day trades."""

    def __init__(self) -> None:
        start = NOW - timedelta(days=700)
        times = [ms(start + timedelta(days=10 * i)) for i in range(71)]
        values = [str(10_000 + 500 * i + (300 if i % 3 else 0)) for i in range(71)]
        profits = [str(500 * i + (300 if i % 3 else 0)) for i in range(71)]
        window = {
            "accountValueHistory": [[t, v] for t, v in zip(times, values)],
            "pnlHistory": [[t, p] for t, p in zip(times, profits)],
        }
        self.portfolio_answer: object = [["allTime", window], ["perpAllTime", window]]
        self.fills = self._fills()

    def _fills(self) -> list[tuple[int, dict[str, object]]]:
        fills: list[tuple[int, dict[str, object]]] = []
        first_open = ms(NOW - timedelta(days=170))
        for trade in range(45):
            opened = first_open + trade * 3 * DAY_MS
            pnl = "40" if trade % 4 else "-20"
            closed = opened + 2 * DAY_MS
            fills.append((opened, self._fill(2 * trade, opened, "B", "0", "0")))
            fills.append((closed, self._fill(2 * trade + 1, closed, "A", "1", pnl)))
        return fills

    @staticmethod
    def _fill(tid: int, time: int, side: str, start: str, pnl: str) -> dict[str, object]:
        return {
            "coin": "ETH",
            "side": side,
            "time": time,
            "sz": "1",
            "px": "1000",
            "startPosition": start,
            "closedPnl": pnl,
            "fee": "0.5",
            "tid": tid,
        }

    async def portfolio(self, address: str) -> object:
        return self.portfolio_answer

    async def user_fills_by_time(self, address: str, *, start_time_ms: int) -> list[object]:
        return [fill for time, fill in self.fills if time >= start_time_ms]


async def test_evaluates_a_candidate_end_to_end():
    verdict = await evaluate(FakeExchange(), ADDRESS, Methodology(), now=NOW)

    assert verdict.selected, verdict.failed_checks
    assert verdict.style is Style.SWING
    assert verdict.confidence.round_trips == 45
    assert verdict.confidence.portfolio_points == 71
    assert verdict.methodology_version == "1"


async def test_only_perpetuals_up_to_the_snapshot_count() -> None:
    exchange = FakeExchange()
    for index, coin in enumerate(("@42", "HYPE/USDC", "xyz:TSLA", "BTC")):
        opened = ms(NOW) + (1 if coin == "BTC" else -2 * DAY_MS)
        for offset, side in enumerate(("B", "A")):
            timestamp = opened + offset * DAY_MS
            row = exchange._fill(100 + index * 2 + offset, timestamp, side, str(offset), "0")
            exchange.fills.append((timestamp, dict(row, coin=coin)))

    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)
    assert metrics.trades.coins == ("ETH", "xyz:TSLA")
    assert metrics.trades.fills_count == 92
    assert metrics.trades.round_trips == 46
    assert metrics.trades.fees == 46.0


async def test_tc_5_2_gap_inside_window_halves_confidence_but_earlier_open_does_not() -> None:
    exchange = FakeExchange()
    exchange.fills.pop(0)
    initial = await evaluate(exchange, ADDRESS, Methodology(), now=NOW)
    assert initial.confidence.history_complete
    exchange.fills.pop(2)
    incomplete = await evaluate(exchange, ADDRESS, Methodology(), now=NOW)
    assert incomplete.confidence.value == initial.confidence.value / 2


async def test_replay_does_not_use_later_portfolio_points() -> None:
    metrics = await collect_metrics(
        FakeExchange(), ADDRESS, window_days=180, now=NOW - timedelta(days=10)
    )
    assert metrics.portfolio.points == 70
    assert metrics.portfolio.account_value == 44_500


async def test_stalled_full_page_marks_history_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hl_trader.ingest.fills.PAGE_SIZE", 2)
    exchange = FakeExchange()
    exchange.fills = exchange.fills[:2]
    exchange.fills[1][1]["time"] = exchange.fills[0][0]
    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)
    assert metrics.trades.fills_truncated


async def test_tc_2_1_reference_account_and_trades() -> None:
    exchange = FakeExchange()
    times = [ms(NOW - timedelta(days=days)) for days in (30, 20, 10, 0)]
    window = {
        "accountValueHistory": list(map(list, zip(times, ["10000", "10100", "9999", "10198.98"]))),
        "pnlHistory": list(map(list, zip(times, ["0", "100", "-1", "198.98"]))),
    }
    exchange.portfolio_answer = [["allTime", window], ["perpAllTime", window]]
    exchange.fills = [
        (time + 150 * DAY_MS, dict(row, time=time + 150 * DAY_MS))
        for time, row in exchange.fills[:4]
    ]
    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)
    # Ten-day returns +1%, -1%, +2% have sample variance 7/30000.
    assert metrics.portfolio == PortfolioMetrics(
        tenure_days=30,
        account_value=10198.98,
        sharpe=2.636737,
        max_drawdown=0.01,
        points=4,
    )
    assert metrics.trades == TradeMetrics(
        round_trips=2,
        fees=2.0,
        win_rate=0.5,
        profit_factor=2,
        expectancy_pct=0.01,
        median_hold_s=172800,
        fills_count=4,
        fills_per_day=0.022222,
        fills_truncated=False,
        liquidated_share=0,
        coins=("ETH",),
    )


async def test_fees_include_rebates_and_only_fully_seen_round_trips() -> None:
    exchange = FakeExchange()
    exchange.fills = exchange.fills[1:5]
    exchange.fills[1][1]["fee"] = "-0.125"
    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)
    assert metrics.trades.round_trips == 1
    assert metrics.trades.fees == 0.375
