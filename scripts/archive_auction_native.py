"""离线归档受信目录中的 Windows 竞价原包。返回成功只表示已存档，数据仍待复核。"""
import argparse
import json
from datetime import date
from pathlib import Path

from qsys.data.pipeline.auction_native import archive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True, help="预建的私有归档目录，需使用绝对路径")
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--session", type=date.fromisoformat, required=True)
    parser.add_argument("--sha256", required=True, help="独立取得的发送端清单摘要，按文件名排序，每行小写哈希、两个空格、文件名、LF")
    args = parser.parse_args()
    report = archive(args.src, args.root, args.warehouse, args.session, args.sha256)
    print(json.dumps({k: report[k] for k in ("session", "status", "rows", "symbols", "visible", "parquet_sha256")}))


if __name__ == "__main__":
    main()
