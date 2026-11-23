#!/usr/bin/env python3
"""#724：直取东财指定证券日的未复权分钟线与日线，不做推断或填充。"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen


SYMBOL = "920289"
DAY = "20261123"
URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
FIELDS = {
    "fields1": "f1,f2,f3,f4,f5,f6",
    "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
}


def fetch(klt: int) -> tuple[bytes, dict]:
    query = urlencode({
        "secid": f"0.{SYMBOL}",
        "klt": klt,
        "fqt": 0,
        "beg": DAY,
        "end": DAY,
        **FIELDS,
    })
    request = Request(f"{URL}?{query}", headers={
        "User-Agent": "qsys-issue724-readonly-probe/1",
        "Referer": "https://quote.eastmoney.com/",
    })
    with urlopen(request, timeout=20) as response:  # noqa: S310 - 固定 HTTPS 主机
        raw = response.read()
    payload = json.loads(raw)
    if payload.get("rc") != 0 or not isinstance(payload.get("data"), dict):
        raise RuntimeError("东财返回失败或结构不符")
    data = payload["data"]
    if data.get("code") != SYMBOL:
        raise RuntimeError("证券代码不符")
    return raw, data


def main() -> None:
    minute_raw, minute = fetch(1)
    daily_raw, daily = fetch(101)
    rows = [row.split(",") for row in minute.get("klines") or []]
    if any(len(row) != 11 or not row[0].startswith("2026-11-23 ") for row in rows):
        raise RuntimeError("分钟行日期或字段数不符")
    top = max(rows, key=lambda row: float(row[3]))
    output = {
        "source": "eastmoney.push2his",
        "symbol": f"{SYMBOL}.BJ",
        "day": "2026-11-23",
        "minute_response_sha256": hashlib.sha256(minute_raw).hexdigest(),
        "daily_response_sha256": hashlib.sha256(daily_raw).hexdigest(),
        "minute_rows": len(rows),
        "minute_max_row": {
            "at": top[0], "open": top[1], "close": top[2], "high": top[3],
            "low": top[4], "volume": top[5], "amount": top[6],
        },
        "daily_rows": daily.get("klines") or [],
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
