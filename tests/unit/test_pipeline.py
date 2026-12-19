from datetime import datetime, timedelta, timezone

import pytest

from hl_trader import pipeline
from hl_trader.domain.methodology import Methodology
from hl_trader.domain.portfolio import PortfolioMetrics, PortfolioPoint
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

    page_size: int = 2000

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
        eligible: list[object] = [fill for time, fill in self.fills if time >= start_time_ms]
        return eligible[: self.page_size]

    async def user_fills(self, address: str) -> list[object]:
        latest = sorted(self.fills, key=lambda item: item[0], reverse=True)[: self.page_size]
        return [fill for _, fill in latest]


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


async def test_collected_snapshot_keeps_latest_portfolio_point_at_cutoff() -> None:
    cutoff = NOW - timedelta(days=9)
    snapshot = await pipeline.collect_snapshot(FakeExchange(), ADDRESS, window_days=180, now=cutoff)

    assert snapshot.portfolio_point == PortfolioPoint(
        NOW - timedelta(days=10), 44_500, 34_500, 34_500
    )
    assert snapshot.metrics.portfolio.account_value == 44_500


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
        perp_days=30,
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
        last_trade_days=15.0,
    )


async def test_fees_include_rebates_and_only_fully_seen_round_trips() -> None:
    exchange = FakeExchange()
    exchange.fills = exchange.fills[1:5]
    exchange.fills[1][1]["fee"] = "-0.125"
    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)
    assert metrics.trades.round_trips == 1
    assert metrics.trades.fees == 0.375


@pytest.mark.parametrize(
    ("trading_pnl", "expected"),
    [
        (["0", "0", "-10", "20"], 10),
        (["-10", "0", "0", "0"], 20),
        (["0", "0", "0", "10"], None),
    ],
)
async def test_perp_days_uses_a_lifetime_point_before_nonzero_perp_pnl(
    trading_pnl: list[str], expected: int | None
) -> None:
    exchange = FakeExchange()
    times = [ms(NOW - timedelta(hours=hours)) for hours in (492, 252, 24, 0)]
    history = [[time, "1000"] for time in times]
    futures_pnl = list(map(list, zip(times, trading_pnl)))
    exchange.portfolio_answer = [
        ["allTime", {"accountValueHistory": history, "pnlHistory": history}],
        ["perpAllTime", {"accountValueHistory": history, "pnlHistory": futures_pnl}],
    ]

    metrics = await collect_metrics(exchange, ADDRESS, window_days=5, now=NOW)

    assert metrics.portfolio.perp_days == expected


async def test_last_trade_days_can_use_a_perp_fill_older_than_the_trade_window() -> None:
    exchange = FakeExchange()
    older = ms(NOW - timedelta(days=200, hours=12))
    yesterday = ms(NOW - timedelta(days=1))
    exchange.fills = [
        (older, exchange._fill(200, older, "B", "0", "0")),
        (ms(NOW), exchange._fill(201, ms(NOW), "B", "1", "0")),
        (yesterday, dict(exchange._fill(202, yesterday, "B", "0", "0"), coin="@42")),
    ]

    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW)

    assert metrics.trades.last_trade_days == 200.5


@pytest.mark.parametrize(("spot_fills_at_end", "expected"), [(False, 36.0), (True, None)])
async def test_last_trade_days_uses_recent_fills_when_forward_pagination_stops(
    monkeypatch: pytest.MonkeyPatch, spot_fills_at_end: bool, expected: float | None
) -> None:
    monkeypatch.setattr("hl_trader.ingest.fills.PAGE_SIZE", 2)
    exchange = FakeExchange()
    exchange.page_size = 2
    if spot_fills_at_end:
        for days in (2, 1):
            timestamp = ms(NOW - timedelta(days=days))
            exchange.fills.append(
                (timestamp, dict(exchange._fill(200 + days, timestamp, "B", "0", "0"), coin="@42"))
            )

    metrics = await collect_metrics(exchange, ADDRESS, window_days=180, now=NOW, max_fill_pages=1)

    assert metrics.trades.fills_truncated
    assert metrics.trades.last_trade_days == expected
