from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.resources import files

import httpx
import pytest
from psycopg import Connection
from psycopg.errors import CheckViolation

from hl_trader.domain.methodology import Methodology, Selection
from hl_trader.domain.portfolio import PortfolioPoint
from hl_trader.storage.metrics import latest_snapshots
from hl_trader.storage.selection import rescore, save_scan, tracked_metric_times
from tests.candidates import candidate
from tests.unit.factories import strong_trader, with_portfolio

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
BASE = Methodology(selection=Selection(tracked_limit=1))
STRICT = Methodology(version="2", selection=Selection(min_score=0.99, tracked_limit=1))


def test_cohort_keeps_both_groups_from_fresh_metrics(connection: Connection) -> None:
    save_scan(connection, [candidate("old")], {"old": strong_trader()}, BASE, NOW)
    at = NOW + DAY
    result = save_scan(
        connection,
        [candidate(address) for address in ("passed", "rejected", "old")],
        {"passed": strong_trader(), "rejected": strong_trader(liquidated_share=0.1)},
        BASE,
        at,
        portfolio_points={"passed": PortfolioPoint(NOW, 250_000, 30_000, 25_000), "rejected": None},
    )

    rescore(connection, STRICT, at + DAY)
    assert connection.execute("SELECT id, started_at FROM cohorts").fetchall() == [
        (result.cohort_id, at)
    ]
    assert connection.execute(
        """SELECT v.address, v.selected, v.judged_at, m.computed_at,
                  cm.portfolio_at, cm.account_value, cm.cumulative_pnl, cm.trading_pnl
           FROM cohort_members cm JOIN verdicts v ON v.id = cm.verdict_id
           JOIN trader_metrics m ON m.id = v.metrics_id
           WHERE cm.cohort_id = %s ORDER BY v.address""",
        (result.cohort_id,),
    ).fetchall() == [
        ("passed", True, at, at, NOW, 250_000, 30_000, 25_000),
        ("rejected", False, at, at, None, None, None, None),
    ]


def test_cohort_write_failure_rolls_back_scan(connection: Connection) -> None:
    connection.execute(
        "ALTER TABLE cohort_members ADD CONSTRAINT reject_fixture CHECK (account_value <> 250000)"
    )
    with pytest.raises(CheckViolation):
        save_scan(
            connection,
            [candidate("a")],
            {"a": strong_trader()},
            BASE,
            NOW,
            portfolio_points={"a": PortfolioPoint(NOW, 250_000, 30_000, 25_000)},
        )

    assert connection.execute("SELECT count(*) FROM candidates").fetchone() == (0,)
    assert connection.execute("SELECT count(*) FROM trader_metrics").fetchone() == (0,)
    assert connection.execute("SELECT count(*) FROM verdicts").fetchone() == (0,)
    assert connection.execute("SELECT count(*) FROM cohorts").fetchone() == (0,)


def test_tc_8_1_rescore_without_http_keeps_both_versions(
    connection: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics = with_portfolio(strong_trader(last_trade_days=0.5), sharpe=None, perp_days=365)
    first = save_scan(connection, [candidate("a"), candidate("b")], {"a": metrics}, BASE, NOW)
    assert first.tracked == {"a"}
    assert latest_snapshots(connection)[0].metrics == metrics
    assert connection.execute("SELECT count(*) FROM candidates").fetchone() == (2,)

    monkeypatch.delattr(httpx.AsyncClient, "send")
    monkeypatch.delattr(httpx.Client, "send")
    second = rescore(connection, STRICT, NOW + DAY)
    assert second.tracked == set()
    assert second.reviews == 1
    rows = connection.execute(
        """SELECT methodology_version, selected, is_tracked, metrics_id, checks, contributions
           FROM verdicts ORDER BY id"""
    ).fetchall()
    assert [row[:3] for row in rows] == [("1", True, True), ("2", False, False)]
    assert rows[0][3] == rows[1][3]
    assert [item["criterion"] for item in rows[1][4] if not item["passed"]] == ["score"]
    assert sum(rows[0][5].values()) == pytest.approx(first.verdicts[0].score.value, abs=1e-6)


def test_tc_n4_1_repeated_rescore_appends_identical_verdicts(connection: Connection) -> None:
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, BASE, NOW)
    first = rescore(connection, STRICT, NOW + DAY)
    second = rescore(connection, STRICT, NOW + DAY * 2)
    assert first.verdicts == second.verdicts
    assert second.reviews == 0
    assert connection.execute(
        "SELECT count(*), count(DISTINCT metrics_id) FROM verdicts"
    ).fetchone() == (3, 1)
    assert connection.execute("SELECT count(*) FROM methodology_versions").fetchone() == (2,)


def test_conflicting_parameters_roll_back_entire_scan(connection: Connection) -> None:
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, BASE, NOW)
    with pytest.raises(ValueError, match="version"):
        save_scan(
            connection,
            [candidate("b")],
            {"b": strong_trader()},
            replace(STRICT, version="1"),
            NOW + DAY,
        )
    assert connection.execute("SELECT address FROM candidates").fetchall() == [("a",)]
    assert len(latest_snapshots(connection)) == 1


def test_tc_10_1_changed_liquidations_trigger_review(connection: Connection) -> None:
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, BASE, NOW)
    result = save_scan(
        connection, [candidate("a")], {"a": strong_trader(liquidated_share=0.1)}, BASE, NOW + DAY
    )
    assert result.reviews == 1
    assert connection.execute(
        """SELECT payload->'reasons', payload->'before'->'selected', payload->'after'->'selected'
           FROM events WHERE kind = 'review'"""
    ).fetchall() == [(["liquidated_share"], True, False)]
    assert connection.execute("SELECT first_seen, last_refreshed FROM candidates").fetchone() == (
        NOW,
        NOW + DAY,
    )
    assert connection.execute("SELECT count(*) FROM trader_metrics").fetchone() == (2,)


def test_tc_n3_1_only_current_candidates_refresh_and_stale_metrics_drop_out(
    connection: Connection,
) -> None:
    candidates = [candidate("b"), candidate("a")]
    metrics = {item.address: strong_trader() for item in candidates}
    result = save_scan(connection, candidates, metrics, BASE, NOW)
    assert result.tracked == {"a"}
    tracked = tracked_metric_times(connection)
    assert tracked == {"a": NOW}
    assert not rescore(connection, BASE, NOW + 8 * DAY).tracked


def test_fees_survive_storage_without_changing_the_verdict(connection: Connection) -> None:
    candidates = [candidate("a")]
    previous = save_scan(connection, candidates, {"a": strong_trader(fees=None)}, BASE, NOW)
    assert latest_snapshots(connection)[0].metrics.trades.fees is None
    current = save_scan(connection, candidates, {"a": strong_trader(fees=-0.125)}, BASE, NOW + DAY)
    assert latest_snapshots(connection)[0].metrics.trades.fees == -0.125
    assert current == previous


def test_existing_snapshot_keeps_unknown_activity_after_schema_update(
    connection: Connection,
) -> None:
    save_scan(connection, [candidate("a")], {"a": strong_trader()}, BASE, NOW)
    connection.execute(
        """ALTER TABLE trader_metrics
           DROP COLUMN IF EXISTS perp_days, DROP COLUMN IF EXISTS last_trade_days"""
    )
    schema = files("hl_trader.storage").joinpath("schema.sql").read_text()
    connection.execute(schema)
    connection.execute(schema)

    snapshot = latest_snapshots(connection)[0]
    assert snapshot.metrics.portfolio.perp_days is None
    assert snapshot.metrics.trades.last_trade_days is None
    assert rescore(connection, BASE, NOW + DAY).tracked == {"a"}
