from datetime import datetime, timedelta
import json

from fastapi.testclient import TestClient

from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.queries.trading import TradingQuery


def test_holding_symbols_isolated_current_only():
    now = datetime(2026, 12, 15, 10)
    position = dict(total_qty=100, available_qty=50, avg_cost=15)
    calls = []

    class Transport:
        stamp = now

        def get_key(self, key):
            calls.append(key)
            return json.dumps(dict(at=self.stamp.isoformat(), cash=12345,
                                   positions={"990001.SH": position, "990002.SH": position | {"total_qty": 0}}))

    transport = Transport()
    query = TradingQuery(transport=transport, clock=lambda: now)
    url = "/api/app/trading/holding-symbols"
    with TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None), trading=query))) as client:
        assert not client.get(url + "?day=2026-12-15").json()["enabled"]
        query.live_mode = False
        assert not client.get(url).json()["enabled"]
        assert calls == []
        query.live_mode = True
        response = client.get(url)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == dict(schema_version=1, enabled=True, at="2026-12-15T10:00:00+08:00",
                                       valid_for_ms=300000, symbols=["990001.SH"])
        assert calls == ["state:account"]
        transport.stamp = now - timedelta(seconds=299)
        assert client.get(url).json()["valid_for_ms"] == 1000
        for seconds in (300, -1):
            transport.stamp = now - timedelta(seconds=seconds)
            assert client.get(url).json() == dict(schema_version=1, enabled=False)
        now = now.replace(hour=0)
        transport.stamp = now - timedelta(seconds=1)
        assert not client.get(url).json()["enabled"]
        query.transport = None
        assert not client.get(url).json()["enabled"]
