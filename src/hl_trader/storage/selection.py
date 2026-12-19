from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime

from psycopg import Connection
from psycopg.types.json import Jsonb

from hl_trader.domain.methodology import Methodology
from hl_trader.domain.metrics import TraderMetrics
from hl_trader.domain.portfolio import PortfolioPoint
from hl_trader.domain.prefilter import Candidate
from hl_trader.domain.review import Decision, review_reasons
from hl_trader.domain.verdict import Verdict, judge, pick_tracked
from hl_trader.storage.cohorts import save_cohort
from hl_trader.storage.metrics import MAX_AGE, latest_snapshots, save_candidates, save_metrics


@dataclass(frozen=True)
class SelectionResult:
    verdicts: list[Verdict]
    tracked: set[str]
    reviews: int
    cohort_id: int | None = None


def save_scan(
    connection: Connection,
    candidates: Sequence[Candidate],
    metrics: Mapping[str, TraderMetrics],
    methodology: Methodology,
    at: datetime,
    *,
    portfolio_points: Mapping[str, PortfolioPoint | None] | None = None,
) -> SelectionResult:
    if not candidates or not metrics:
        raise ValueError("пустой срез, отбор не изменён")
    if not metrics.keys() <= {item.address for item in candidates}:
        raise ValueError("метрики получены для адреса вне списка кандидатов")
    if portfolio_points is not None and portfolio_points.keys() != metrics.keys():
        raise ValueError("состав когорты должен совпадать с адресами свежих метрик")
    with connection.transaction():
        save_candidates(connection, candidates, at)
        save_metrics(connection, metrics, at, methodology.selection.window_days)
        result = rescore(connection, methodology, at)
        if portfolio_points is None:
            return result
        return replace(result, cohort_id=save_cohort(connection, at, portfolio_points))


def _register_version(connection: Connection, methodology: Methodology, at: datetime) -> None:
    parameters = Jsonb(asdict(methodology))
    connection.execute(
        """INSERT INTO methodology_versions (version, parameters, effective_at)
           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
        (methodology.version, parameters, at),
    )
    if not connection.execute(
        "SELECT 1 FROM methodology_versions WHERE version = %s AND parameters = %s",
        (methodology.version, parameters),
    ).fetchone():
        raise ValueError("параметры версии уже зафиксированы, укажите другую --version")


def tracked_metric_times(connection: Connection) -> dict[str, datetime]:
    rows = connection.execute("""
        SELECT v.address, m.computed_at FROM verdicts v
        JOIN trader_metrics m ON m.id = v.metrics_id
        WHERE v.is_tracked AND v.judged_at = (SELECT max(judged_at) FROM verdicts)
    """)
    return dict(rows.fetchall())


def _clear_inactive_positions(connection: Connection, tracked: set[str]) -> None:
    addresses = (list(tracked),)
    connection.execute("DELETE FROM position_polls WHERE NOT (address = ANY(%s))", addresses)
    connection.execute("DELETE FROM positions WHERE NOT (address = ANY(%s))", addresses)


def _last_decisions(connection: Connection) -> dict[str, Decision]:
    rows = connection.execute("""
        SELECT DISTINCT ON (address) address, selected, score, confidence, checks FROM verdicts
        ORDER BY address, judged_at DESC, id DESC
    """)
    return {
        address: Decision(
            selected,
            score,
            confidence,
            tuple(check["criterion"] for check in checks if not check["passed"]),
        )
        for address, selected, score, confidence, checks in rows
    }


def _active_candidates(connection: Connection) -> set[str]:
    rows = connection.execute("""
        SELECT address FROM candidates
        WHERE last_refreshed = (SELECT max(last_refreshed) FROM candidates)
    """)
    return {row[0] for row in rows}


def rescore(connection: Connection, methodology: Methodology, at: datetime) -> SelectionResult:
    with connection.transaction():
        connection.execute("LOCK TABLE verdicts IN SHARE ROW EXCLUSIVE MODE")
        if connection.execute(
            "SELECT 1 FROM verdicts WHERE judged_at >= %s LIMIT 1", (at,)
        ).fetchone():
            raise ValueError("уже есть более свежий или совпадающий по времени расчёт")
        _register_version(connection, methodology, at)
        snapshots = latest_snapshots(connection)
        if not snapshots:
            raise ValueError("нет метрик, сначала выполните scan --save")
        if any(item.window_days != methodology.selection.window_days for item in snapshots):
            raise ValueError("изменилось окно расчёта, нужны новые метрики")
        active = _active_candidates(connection)
        verdicts = [judge(item.address, item.metrics, methodology) for item in snapshots]
        eligible = [
            verdict
            for item, verdict in zip(snapshots, verdicts, strict=True)
            if item.address in active and at - item.computed_at <= MAX_AGE
        ]
        tracked = {v.address for v in pick_tracked(eligible, methodology.selection.tracked_limit)}
        _clear_inactive_positions(connection, tracked)
        previous = _last_decisions(connection)
        reviews = 0
        for item, verdict in zip(snapshots, verdicts, strict=True):
            _append_verdict(connection, item.id, verdict, at, item.address in tracked)
            if item.address in previous:
                reviews += _record_review(connection, previous[item.address], verdict, at)
        return SelectionResult(verdicts, tracked, reviews)


def _append_verdict(
    connection: Connection, metrics_id: int, verdict: Verdict, at: datetime, tracked: bool
) -> None:
    connection.execute(
        """
        INSERT INTO verdicts (address, metrics_id, methodology_version, judged_at, selected,
                              is_tracked, score, confidence, style, contributions, checks)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            verdict.address,
            metrics_id,
            verdict.methodology_version,
            at,
            verdict.selected,
            tracked,
            verdict.score.value,
            verdict.confidence.value,
            verdict.style.value,
            Jsonb(verdict.score.contributions),
            Jsonb([{**asdict(check), "passed": check.passed} for check in verdict.checks]),
        ),
    )


def _record_review(
    connection: Connection, previous: Decision, verdict: Verdict, at: datetime
) -> bool:
    reasons = review_reasons(previous, verdict)
    if not reasons:
        return False
    payload = {
        "before": asdict(previous),
        "after": asdict(Decision.from_verdict(verdict)),
        "reasons": reasons,
        "version": verdict.methodology_version,
    }
    connection.execute(
        """INSERT INTO events (address, kind, event_type, occurred_at, payload)
           VALUES (%s, 'review', 'verdict_changed', %s, %s)""",
        (verdict.address, at, Jsonb(payload)),
    )
    return True
