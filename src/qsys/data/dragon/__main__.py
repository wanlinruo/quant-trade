"""每日盘后独立采集。"""
from datetime import timedelta
import os
from pathlib import Path
import time
import tomllib

import requests

from qsys.data.events.snapshot import clock, writer
from qsys.data.events.sources import fetch, safe_reason

from .report import build
from .store import publish, read


def main():
    try:
        root = Path("/var/lib/qsys-dragon")
        with writer(root) as fd, requests.Session() as session:
            session.trust_env = False
            path = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "tushare.toml"
            config = tomllib.loads(path.read_text())
            if set(config) != {"schema_version", "tushare"} or set(config["tushare"]) != {"token"}:
                return 1
            token = config["tushare"]["token"]
            if not isinstance(token, str) or not token.strip():
                return 1

            def query(*args):
                time.sleep(0.65)
                return fetch(session, token, *args)

            now = clock()
            report = build(query, now.date() - timedelta(days=int(now.hour < 20)), clock)
            publish(root, fd, report)
            if read(root) != report:
                return 1
            print("dragon", report.session, len(report.entries), report.fingerprint)
            return 0
    except Exception as exc:
        print("dragon failed", type(exc).__name__, safe_reason(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
