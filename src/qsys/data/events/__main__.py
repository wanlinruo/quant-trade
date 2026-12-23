"""公司事件单次采集。凭证由 systemd 提供，无命令行令牌。"""
from datetime import timedelta
import os
from pathlib import Path
import time
import tomllib

import requests

from .snapshot import CURRENT, CompanyEvents, clock, publish, read, writer
from .sources import PAGED_SOURCES, collect_batches, fetch, safe_reason
from .watch import scan


def collect(root, session, token):
    def query(name, params, fields, cap):
        time.sleep(0.6)
        return fetch(
            session,
            token,
            name,
            params,
            fields,
            cap,
            max_pages=PAGED_SOURCES.get(name, 1),
            pause=lambda: time.sleep(0.6),
        )

    with writer(root) as fd:
        previous = read(root, fresh=False).batches if os.path.lexists(root / CURRENT) else []
        now = clock()
        batches = list(collect_batches(query, now.date(), previous, clock))
        moves, error = None, None
        try:
            moves = scan(query, now.date() - timedelta(days=int(now.hour < 16)))
        except Exception as exc:
            error = safe_reason(exc)
        view = CompanyEvents(schema_version=1, created=clock(), batches=batches,
                             scan=moves, scan_error=error)
        publish(root, fd, view)
        return view


def failed_batch(batch):
    if batch.error == "部分或全部行隔离" and batch.items:
        return False
    return bool(batch.error)


def main():
    try:
        credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "tushare.toml"
        config = tomllib.loads(credential.read_text())
        if set(config) != {"schema_version", "tushare"} or set(config["tushare"]) != {"token"}:
            return 1
        token = config["tushare"]["token"]
        if not isinstance(token, str) or not token.strip():
            return 1
        with requests.Session() as session:
            session.trust_env = False
            view = collect(Path("/var/lib/qsys-events"), session, token)
        failed = sum(bool(b.error) for b in view.batches)
        print("company-events", view.created.isoformat(), "incomplete", failed,
              "scan", view.scan.session if view.scan else "missing")
        return int(view.scan is None or any(failed_batch(b) for b in view.batches))
    except Exception:
        print("company-events collection failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
