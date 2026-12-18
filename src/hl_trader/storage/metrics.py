from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from psycopg import Connection
from psycopg.rows import dict_row

from hl_trader.domain.metrics import TraderMetrics
from hl_trader.domain.portfolio import PortfolioMetrics
from hl_trader.domain.prefilter import Candidate
from hl_trader.domain.trade_metrics import TradeMetrics

MAX_AGE = timedelta(days=7)


@dataclass(frozen=True)
class Snapshot:
    id: int
    address: str
    computed_at: datetime
    window_days: float
    metrics: TraderMetrics


def save_candidates(connection: Connection, candidates: Sequence[Candidate], at: datetime) -> None:
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO candidates (address, first_seen, last_refreshed, account_value,
                                    pnl_all_time, roi_all_time, volume_all_time, priority)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (address) DO UPDATE SET
                last_refreshed = EXCLUDED.last_refreshed, account_value = EXCLUDED.account_value,
                pnl_all_time = EXCLUDED.pnl_all_time, roi_all_time = EXCLUDED.roi_all_time,
                volume_all_time = EXCLUDED.volume_all_time, priority = EXCLUDED.priority
            """,
            [
                (
                    item.address,
                    at,
                    at,
                    item.entry.account_value,
                    item.entry.all_time.pnl,
                    item.entry.all_time.roi,
                    item.entry.all_time.volume,
                    item.priority,
                )
                for item in candidates
            ],
        )


def save_metrics(
    connection: Connection, metrics: Mapping[str, TraderMetrics], at: datetime, window_days: float
) -> None:
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO trader_metrics (
                address, computed_at, window_days, tenure_days, perp_days, account_value, sharpe,
                max_drawdown, portfolio_points, round_trips, fees, win_rate, profit_factor,
                expectancy_pct, median_hold_s, fills_count, fills_per_day, fills_truncated,
                last_trade_days, liquidated_share, coins
            ) VALUES (
                %(address)s, %(at)s, %(window_days)s, %(tenure_days)s, %(perp_days)s, %(account_value)s,
                %(sharpe)s, %(max_drawdown)s, %(points)s, %(round_trips)s, %(fees)s, %(win_rate)s,
                %(profit_factor)s, %(expectancy_pct)s, %(median_hold_s)s, %(fills_count)s,
                %(fills_per_day)s, %(fills_truncated)s, %(last_trade_days)s,
                %(liquidated_share)s, %(coins)s
            )
            """,
            [
                {
                    **asdict(item.portfolio),
                    **asdict(item.trades),
                    "coins": list(item.trades.coins),
                    "address": address,
                    "at": at,
                    "window_days": window_days,
                }
                for address, item in metrics.items()
            ],
        )


def latest_snapshots(connection: Connection) -> list[Snapshot]:
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("""
            SELECT DISTINCT ON (address) * FROM trader_metrics
            ORDER BY address, computed_at DESC
        """)
        return [
            Snapshot(
                id=row["id"],
                address=row["address"],
                computed_at=row["computed_at"],
                window_days=row["window_days"],
                metrics=TraderMetrics(
                    portfolio=PortfolioMetrics(
                        tenure_days=row["tenure_days"],
                        account_value=float(row["account_value"]),
                        sharpe=row["sharpe"],
                        max_drawdown=row["max_drawdown"],
                        points=row["portfolio_points"],
                        perp_days=row["perp_days"],
                    ),
                    trades=TradeMetrics(
                        round_trips=row["round_trips"],
                        fees=float(row["fees"]) if row["fees"] is not None else None,
                        win_rate=row["win_rate"],
                        profit_factor=row["profit_factor"],
                        expectancy_pct=row["expectancy_pct"],
                        median_hold_s=row["median_hold_s"],
                        fills_count=row["fills_count"],
                        fills_per_day=row["fills_per_day"],
                        fills_truncated=row["fills_truncated"],
                        liquidated_share=row["liquidated_share"],
                        coins=tuple(row["coins"]),
                        last_trade_days=row["last_trade_days"],
                    ),
                ),
            )
            for row in cursor
        ]
