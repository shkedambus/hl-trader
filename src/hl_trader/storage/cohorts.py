from collections.abc import Mapping
from datetime import datetime

from psycopg import Connection

from hl_trader.domain.portfolio import PortfolioPoint


def save_cohort(
    connection: Connection,
    at: datetime,
    portfolio_points: Mapping[str, PortfolioPoint | None],
) -> int:
    rows = connection.execute(
        """SELECT v.address, v.id FROM verdicts v
           JOIN trader_metrics m ON m.id = v.metrics_id
           WHERE v.judged_at = %s AND m.computed_at = %s AND v.address = ANY(%s)""",
        (at, at, list(portfolio_points)),
    )
    verdict_ids: dict[str, int] = dict(rows.fetchall())
    if verdict_ids.keys() != portfolio_points.keys():
        raise ValueError("для когорты не найдены вердикты по свежим метрикам всех участников")

    row = connection.execute(
        "INSERT INTO cohorts (started_at) VALUES (%s) RETURNING id", (at,)
    ).fetchone()
    assert row is not None
    cohort_id: int = row[0]
    with connection.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO cohort_members
               (cohort_id, verdict_id, portfolio_at, account_value, cumulative_pnl, trading_pnl)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            [
                (
                    cohort_id,
                    verdict_ids[address],
                    point.at if point is not None else None,
                    point.account_value if point is not None else None,
                    point.cumulative_pnl if point is not None else None,
                    point.trading_pnl if point is not None else None,
                )
                for address, point in portfolio_points.items()
            ],
        )
    return cohort_id
