from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from hl_trader.domain.methodology import Methodology
from hl_trader.domain.metrics import TraderMetrics
from hl_trader.domain.numbers import SECONDS_PER_DAY
from hl_trader.domain.portfolio import PortfolioPoint, build_portfolio_metrics
from hl_trader.domain.round_trips import Fill, replay_fills
from hl_trader.domain.trade_metrics import build_trade_metrics
from hl_trader.domain.verdict import Verdict, judge
from hl_trader.hl.parsing import to_epoch_ms
from hl_trader.ingest.fills import FillsFetcher, fetch_fills, parse_fills
from hl_trader.ingest.portfolio import parse_account_history

DEFAULT_MAX_FILL_PAGES = 5


@dataclass(frozen=True)
class CollectedSnapshot:
    metrics: TraderMetrics
    portfolio_point: PortfolioPoint | None


class EvaluationClient(FillsFetcher, Protocol):
    async def portfolio(self, address: str) -> object: ...

    async def user_fills(self, address: str) -> list[object]: ...


async def collect_metrics(
    client: EvaluationClient,
    address: str,
    *,
    window_days: float,
    now: datetime,
    max_fill_pages: int = DEFAULT_MAX_FILL_PAGES,
) -> TraderMetrics:
    snapshot = await collect_snapshot(
        client, address, window_days=window_days, now=now, max_fill_pages=max_fill_pages
    )
    return snapshot.metrics


async def collect_snapshot(
    client: EvaluationClient,
    address: str,
    *,
    window_days: float,
    now: datetime,
    max_fill_pages: int = DEFAULT_MAX_FILL_PAGES,
) -> CollectedSnapshot:
    history = parse_account_history(await client.portfolio(address))
    portfolio_point = next((point for point in reversed(history) if point.at <= now), None)
    page = await fetch_fills(
        client,
        address,
        start_time_ms=to_epoch_ms(now - timedelta(days=window_days)),
        max_pages=max_fill_pages,
    )
    fills = [fill for fill in page.fills if fill.at <= now and not fill.is_spot]
    last_fill_at = _last_perp_fill_at(fills, now)
    if page.truncated or last_fill_at is None:
        recent_fills = parse_fills(await client.user_fills(address), address=address)
        last_fill_at = _last_perp_fill_at(recent_fills, now)
    trips, has_gaps = replay_fills(fills)
    metrics = TraderMetrics(
        portfolio=build_portfolio_metrics(history, now=now, window_days=window_days),
        trades=build_trade_metrics(
            trips,
            fills_count=len(fills),
            fills_truncated=page.truncated or has_gaps,
            window_days=window_days,
            last_trade_days=(now - last_fill_at).total_seconds() / SECONDS_PER_DAY
            if last_fill_at is not None
            else None,
        ),
    )
    return CollectedSnapshot(metrics, portfolio_point)


def _last_perp_fill_at(fills: list[Fill], now: datetime) -> datetime | None:
    return max((fill.at for fill in fills if fill.at < now and not fill.is_spot), default=None)


async def evaluate(
    client: EvaluationClient, address: str, methodology: Methodology, *, now: datetime
) -> Verdict:
    metrics = await collect_metrics(
        client, address, window_days=methodology.selection.window_days, now=now
    )
    return judge(address, metrics, methodology)
