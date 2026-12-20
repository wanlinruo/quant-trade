"""单次采集或导入。无默认任务、无账户依赖、无后台线程。"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from xml.etree.ElementTree import ParseError

from requests import RequestException

from .feed import MAX_BYTES, deadline, download, parse
from .models import FEEDS, Submission
from .store import clock, collector, failed, publish, writer


def no_duplicates(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("重复字段")
    return dict(pairs)


def ingest(db, channel):
    try:
        with deadline():
            if channel == "manual":
                body = sys.stdin.buffer.read(MAX_BYTES + 1)
                received = clock()
                if len(body) > MAX_BYTES:
                    raise ValueError("批次过大")
                entries = json.loads(body.decode(), object_pairs_hook=no_duplicates)
                if not isinstance(entries, list) or not 0 < len(entries) <= 1000:
                    raise ValueError("无效批次")
                items = [Submission.model_validate(x) for x in entries]
                batch = [(item, item.published) for item in items]
            else:
                body = download(channel)
                received = clock()
                batch = parse(channel, body)
        return publish(db, channel, batch, received)
    except (ValueError, OSError, ParseError, RequestException, OverflowError,
            sqlite3.Error, RecursionError, TypeError, IndexError) as exc:
        failed(db, channel, type(exc).__name__)
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("channel", choices=[*FEEDS, "manual", "poll", "report"], help="manual 仅从标准输入读取授权 JSON 数组")
    args = parser.parse_args()
    os.umask(0o027)
    try:
        if args.channel == "report":
            from qsys.webapp.queries.news_monitor import report
            print(json.dumps(report(args.root), ensure_ascii=False))
            return 0
        with collector(args.root):
            if args.channel == "poll":
                from .poll import run
                return run(args.root)
            with writer(args.root) as db:
                count = ingest(db, args.channel)
    except (ValueError, OSError, sqlite3.Error, RuntimeError):
        print("资讯目录不可用或已有任务", file=sys.stderr)
        return 1
    if count is None:
        print("本次资讯批次被拒绝，保留上次结果", file=sys.stderr)
        return 1
    print(f"{args.channel} 新增版本 {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
