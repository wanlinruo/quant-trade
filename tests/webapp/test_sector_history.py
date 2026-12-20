"""真实 HTTP 入口、交易日选择和拒绝回退。"""

from datetime import timedelta

from qsys.webapp.queries import sector
from tests.board.test_close_readback import write
from tests.board.test_reconcile_evidence import DAY
from tests.webapp.test_sector import NOW, client
from tests.webapp.test_sector_candidate import material  # noqa: F401
from tests.webapp.test_sector_sessions import session  # noqa: F401

URL = "/api/app/sector?view=review&day="


def test_history_uses_current_inputs(session, monkeypatch):
    monkeypatch.setattr(sector, "FIRST_SESSION", DAY)
    monkeypatch.setattr(sector, "datetime", type("Clock", (sector.datetime,), {"now": lambda tz: NOW}))
    for key in list(sector.APPROVED):
        monkeypatch.delitem(sector.APPROVED, key)
    monkeypatch.setitem(sector.APPROVED, DAY - timedelta(days=1), "old")
    query = sector.SectorQuery(*session[:3])
    api = client(query)
    calendar = [dict(market="SSE", dt=DAY + timedelta(days=i), is_open=i < 3)
                for i in range(-1, 4)]
    write(session[0], "trading_calendar", calendar)
    default = api.get(URL+"latest")
    assert default.headers["cache-control"] == "no-store"
    page = default.json()
    assert page["selected_day"] == "2026-12-18" and page["requested"] == "latest"
    assert page["days"] == ["2026-12-18", "2026-12-17", str(DAY), "2026-12-15"]
    assert page["result"]["scope"] == "unavailable" and "review" not in page["result"]
    response = api.get(URL+str(DAY)).json()
    data = response["result"]
    assert data["scope"] == "research" and data["review"]["reviewed_at"] is None
    assert data["day"] == data["review"]["day"] == str(DAY)
    assert data["version"] == data["review"]["version"]
    assert data["review"]["summary"]["valid"] == 2
    assert data["review"]["concepts"][0]["metrics"]["change"]["value"] is None
    for day in ("latest&at=09:30", "latest&view=review", "latest&day=latest", "20261216", "2026-12-19"):
        assert api.get(URL+day).json()["scope"] == "unavailable"
    write(session[0], "trading_calendar", calendar[:-1])
    assert api.get(URL+"latest").json()["scope"] == "unavailable"


def test_new_version_binds_previous_session():
    from dataclasses import replace
    from datetime import datetime

    import polars as pl

    from qsys.webapp.queries.sector_archive import ArchiveDay
    from tests.board.test_concept_breadth import sample

    previous = DAY - timedelta(days=1)
    rows = []
    for d in (previous, DAY):
        x = sample(d)
        inputs = replace(x, limits=x.limits.with_columns(pl.lit(0).alias("open_times")))
        rows.append(ArchiveDay(inputs, {}, {k: k for k in x.snapshot.members},
                               datetime.combine(d, NOW.time()), 1))
    first = sector._present(rows, NOW, versions={previous: "a", DAY: "b"})
    second = sector._present(rows, NOW, versions={previous: "c", DAY: "b"})
    assert first.version != second.version
    assert second.version == second.review.version and second.review.reviewed_at is None
