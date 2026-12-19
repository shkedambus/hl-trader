import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from hl_trader.cli import parse_args, scan, scan_queue
from hl_trader.domain.methodology import Methodology
from tests.candidates import candidate


def test_cohort_flag_requires_saved_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["hl-trader", "scan", "--cohort"])
    with pytest.raises(SystemExit) as unsaved:
        parse_args()
    assert unsaved.value.code == 2

    monkeypatch.setattr("sys.argv", ["hl-trader", "scan", "--save", "--cohort"])
    assert parse_args().cohort


async def test_tc_1_2_only_candidates_receive_paid_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = "0x" + "11" * 20
    rejected = "0x" + "22" * 20
    performance = [["allTime", {"pnl": "20000", "roi": "1", "vlm": "2000000"}]]
    rows = [
        {"ethAddress": address, "accountValue": value, "windowPerformances": performance}
        for address, value in [(candidate, "20000"), (rejected, "5000")]
    ]
    requests: list[tuple[str, str]] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"leaderboardRows": rows}, request=request)
        body = json.loads(request.content)
        requests.append((body["type"], body["user"]))
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = await scan(10, Methodology(), save=False)
    assert requests == [
        ("portfolio", candidate),
        ("userFillsByTime", candidate),
        ("userFills", candidate),
    ]
    assert [item.address for item in result.verdicts] == [candidate]


def test_tc_n3_1_refresh_tracked_candidates_before_the_next_daily_deadline() -> None:
    now = datetime.now(timezone.utc)
    candidates = [candidate("b"), candidate("a")]
    tracked = {"a": now - timedelta(days=6)}
    assert scan_queue(candidates, 1, tracked, now) == ["b", "a"]
    assert scan_queue(candidates[:1], 1, tracked, now) == ["b"]
    assert scan_queue(candidates, 1, tracked, now - timedelta(days=1)) == ["b"]
