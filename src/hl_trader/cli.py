from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import psycopg

from hl_trader.domain.methodology import Methodology
from hl_trader.domain.metrics import TraderMetrics
from hl_trader.domain.portfolio import PortfolioPoint
from hl_trader.domain.prefilter import Candidate, select_candidates
from hl_trader.domain.verdict import judge, pick_tracked
from hl_trader.hl.info_client import InfoClient, RateLimitExhausted
from hl_trader.hl.leaderboard import LeaderboardClient
from hl_trader.ingest.leaderboard import parse_entries
from hl_trader.pipeline import collect_snapshot
from hl_trader.report import format_verdict_row
from hl_trader.storage.db import apply_schema
from hl_trader.storage.metrics import MAX_AGE
from hl_trader.storage.selection import SelectionResult, rescore, save_scan, tracked_metric_times
from hl_trader.tracking import poll

HTTP_TIMEOUT_S = 60.0


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL не задан")
    return url


def scan_queue(
    candidates: list[Candidate], candidate_count: int, tracked: dict[str, datetime], now: datetime
) -> list[str]:
    # Refresh before the next daily run could miss the seven-day deadline.
    due = now - MAX_AGE + timedelta(days=1)
    return [
        item.address
        for rank, item in enumerate(candidates)
        if rank < candidate_count or (item.address in tracked and tracked[item.address] <= due)
    ]


async def scan(
    candidate_count: int, methodology: Methodology, save: bool, *, cohort: bool = False
) -> SelectionResult:
    tracked: dict[str, datetime] = {}
    if save:
        with psycopg.connect(database_url()) as connection:
            tracked = tracked_metric_times(connection)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as http:
        entries = parse_entries(await LeaderboardClient(http).fetch_rows())
        candidates = select_candidates(entries, methodology.prefilter)
        print(f"рейтинг: {len(entries)} аккаунтов, после отсева: {len(candidates)} кандидатов")
        now = datetime.now(timezone.utc)
        client = InfoClient(http)
        metrics: dict[str, TraderMetrics] = {}
        portfolio_points: dict[str, PortfolioPoint | None] | None = {} if cohort else None
        queue = scan_queue(candidates, candidate_count, tracked, now)
        for index, address in enumerate(queue, start=1):
            print(f"загрузка метрик {index}/{len(queue)}", file=sys.stderr, flush=True)
            snapshot = await collect_snapshot(
                client, address, window_days=methodology.selection.window_days, now=now
            )
            metrics[address] = snapshot.metrics
            if portfolio_points is not None:
                portfolio_points[address] = snapshot.portfolio_point
    if save:
        with psycopg.connect(database_url()) as connection:
            return save_scan(
                connection, candidates, metrics, methodology, now, portfolio_points=portfolio_points
            )
    verdicts = [judge(address, item, methodology) for address, item in metrics.items()]
    selected = pick_tracked(verdicts, methodology.selection.tracked_limit)
    return SelectionResult(verdicts, {item.address for item in selected}, 0)


def print_result(result: SelectionResult) -> None:
    for verdict in result.verdicts:
        print(format_verdict_row(verdict))
    count = sum(verdict.selected for verdict in result.verdicts)
    print(
        f"отобрано: {count} из {len(result.verdicts)}, в отслеживании: {len(result.tracked)}, "
        f"пересмотров: {result.reviews}"
    )
    if result.cohort_id is not None:
        print(f"сохранена когорта №{result.cohort_id}")


async def poll_once() -> None:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as http:
        with psycopg.connect(database_url(), autocommit=True) as connection:
            count = await poll(connection, InfoClient(http))
    print(f"изменений позиций: {count}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hl-trader")
    commands = parser.add_subparsers(dest="command", required=True)
    scanner = commands.add_parser("scan", help="отсев по рейтингу и оценка лучших кандидатов")
    scanner.add_argument(
        "--candidates",
        "--top",
        type=int,
        default=10,
        help="сколько первых кандидатов после предварительного отсева оценить",
    )
    scanner.add_argument("--save", action="store_true", help="записать результат в PostgreSQL")
    scanner.add_argument("--cohort", action="store_true", help="зафиксировать когорту при --save")
    scorer = commands.add_parser("rescore", help="пересчитать вердикты без запросов к бирже")
    for command in (scanner, scorer):
        command.add_argument("--version", default=Methodology.version)
        command.add_argument("--min-score", type=float, default=Methodology.selection.min_score)
        command.add_argument(
            "--min-confidence", type=float, default=Methodology.selection.min_confidence
        )
    commands.add_parser("poll", help="один опрос позиций отслеживаемых трейдеров")
    commands.add_parser("db-init", help="создать таблицы в DATABASE_URL")
    args = parser.parse_args()
    if args.command == "scan":
        if args.candidates < 1:
            parser.error("--candidates должен быть положительным")
        if args.cohort and not args.save:
            parser.error("--cohort требует --save")
    if args.command in ("poll", "db-init"):
        return args
    if not args.version.strip():
        parser.error("--version не может быть пустой")
    if not 0 <= args.min_confidence <= 1:
        parser.error("--min-confidence должен быть в диапазоне от 0 до 1")
    if not 0 <= args.min_score <= 1:
        parser.error("--min-score должен быть в диапазоне от 0 до 1")
    return args


def main() -> None:
    args = parse_args()
    try:
        if args.command == "db-init":
            apply_schema(database_url())
            print("схема применена")
            return
        if args.command == "poll":
            asyncio.run(poll_once())
            return
        methodology = Methodology(
            version=args.version,
            selection=replace(
                Methodology.selection, min_score=args.min_score, min_confidence=args.min_confidence
            ),
        )
        if args.command == "scan":
            result = asyncio.run(scan(args.candidates, methodology, args.save, cohort=args.cohort))
        else:
            with psycopg.connect(database_url()) as connection:
                result = rescore(connection, methodology, datetime.now(timezone.utc))
        print_result(result)
    except (ValueError, psycopg.Error, httpx.HTTPError, RateLimitExhausted) as error:
        sys.exit(str(error))
