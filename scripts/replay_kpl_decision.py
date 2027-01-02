"""只读重放 KPL 模拟盘实际消费的行情，核对到 09:25:15 为止的决策，不撮合、不发单。"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from qsys.ops.trading_chain import _KPL_STRATEGY_ID, _KPL_VERSION_ID
from qsys.paper.kpl_decision import ACCOUNT_DIGEST
from qsys.research.kpl_auction_shadow.decision_replay import replay_files


def replay(root: Path, day: date):
    return replay_files(root, day, (ACCOUNT_DIGEST, _KPL_STRATEGY_ID, _KPL_VERSION_ID))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--session", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(replay(args.root, args.session), ensure_ascii=False))


if __name__ == "__main__":
    main()
