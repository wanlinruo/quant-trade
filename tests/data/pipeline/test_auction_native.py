import hashlib
import json
import os
from datetime import datetime
from types import SimpleNamespace

import polars as pl
import pytest

from qsys.data.pipeline import auction_native as native
from scripts import auction_capture as capture

DAY = datetime(2026, 12, 28, 9, 15, tzinfo=native.CST)
BASE = int(DAY.timestamp()) * 1000
SYMBOLS = ["000001.SZ", "600000.SH", "920001.BJ"]


def digest(src):
    lines = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in sorted(src.iterdir()))
    return hashlib.sha256(lines.encode()).hexdigest()


def change(path, **updates):
    data = json.loads(path.read_bytes())
    path.write_text(json.dumps({**data, **updates}))


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    src, root, wh = (tmp_path.resolve() / d for d in ("source", "output", "warehouse"))
    src.mkdir()
    root.mkdir(mode=0o700)
    monkeypatch.setattr(native.shutil, "disk_usage", lambda p: SimpleNamespace(free=30 * 1024**3))
    for name, columns in [
        ("trading_calendar", dict(is_open=[True])),
        ("price_limits_daily", dict(symbol=SYMBOLS + ["000002.SZ", "900901.SH"])),
        ("suspend_daily", dict(symbol=["000002.SZ"], suspend_type=["S"], suspend_timing=[None])),
    ]:
        folder = wh / name / "year=2026"
        folder.mkdir(parents=True)
        pl.DataFrame(columns).with_columns(pl.lit(DAY.date()).alias("dt")).write_parquet(folder / "part.parquet")
    capture.write_json(src / "started.json", dict(probe=False, started_ns=BASE * 1000000))
    universe = capture.write_json(src / "universe.json", SYMBOLS)
    a = capture.Archive(src, DAY, SYMBOLS, False)
    tick = {k: 1 for k in native.PRICES + native.COUNTS}
    tick.update({k: [1] * 5 for k in native.BOOK})
    for i, offset in enumerate([300000, 300000, 600000, 600000, 600000]):
        a.add((BASE + [300001, 300002, 600001, 615000, 615001][i]) * 1000000,
              {SYMBOLS[max(0, i - 2)]: dict(tick, time=BASE + offset, bidPrice=[0 if i == 1 else 1] * 5)})
    a.flush()
    markets = capture.coverage(SYMBOLS, a.latest)
    capture.write_json(src / "coverage.json", markets)
    capture.write_json(src / "manifest.json", dict(
        schema=1, session=DAY.date().isoformat(), status="pending_review", source="xtdata.subscribe_whole_quote",
        parts=a.parts, stats=a.stats, markets=markets, universe=universe, finished_ns=(BASE + 665000) * 1000000))
    return src, root, wh, DAY.date()


def test_observations_and_no_overwrite(bundle):
    src, root, _, day = bundle
    report = native.archive(*bundle, digest(src))
    dest = root / day.isoformat()
    assert json.loads((dest / "receipt.json").read_bytes()) == report
    assert report["status"] == "pending_review"
    assert report["missing"] == report["full_day_halts"] == ["000002.SZ"]
    assert report["absent_final_nonhalt"] == []
    assert report["adjacent_same_timestamp"] == 1
    assert report["missing_minutes"] == [0, 1, 2, 3, 4, 6, 7, 8, 9]
    assert report["visible"] == {"09:20:15": 0, "09:24:00": 0, "09:25:15": 2}
    assert report["received_by_cutoff"]["09:20:15"] == 1
    assert pl.read_parquet(dest / "quotes.parquet").select("part", "line").rows() == [
        (0, 1), (0, 2), (1, 1), (1, 2), (1, 3)]
    with pytest.raises(FileExistsError):
        native.archive(*bundle, digest(src))
    assert json.loads((dest / "receipt.json").read_bytes()) == report


@pytest.mark.parametrize("case", ["digest", "probe", "missing", "partial", "stats", "hash", "link", "symlink",
                                  "coverage", "duplicate", "disk", "interrupted", "future", "schema"])
def test_reject_without_receipt(bundle, case, monkeypatch):
    src, root, _, day = bundle
    manifest, part = src / "manifest.json", src / "part-0000.jsonl.gz"
    if case == "probe":
        change(src / "started.json", probe=True)
    elif case == "missing":
        part.unlink()
    elif case == "partial":
        (src / "failed.json").touch()
    elif case in ("stats", "future"):
        stats = json.loads(manifest.read_bytes())["stats"]
        change(manifest, stats={**stats, "rows" if case == "stats" else "future": 1})
    elif case == "hash":
        part.write_bytes(part.read_bytes()[:-1])
    elif case in ("link", "symlink"):
        target = part.rename(root / "outside")
        (os.link if case == "link" else os.symlink)(target, part)
    elif case == "coverage":
        change(src / "coverage.json", SH={})
    elif case == "duplicate":
        manifest.write_bytes(b'{"schema":1,' + manifest.read_bytes()[1:])
    elif case == "disk":
        monkeypatch.setattr(native.shutil, "disk_usage", lambda p: SimpleNamespace(free=0))
    elif case == "interrupted":
        def fail(*args):
            raise OSError("write failed")
        monkeypatch.setattr(native, "_write_parquet", fail)
    elif case == "schema":
        change(manifest, schema=True)
    with pytest.raises((ValueError, OSError)):
        native.archive(*bundle, "0" * 64 if case == "digest" else digest(src))
    assert not (root / day.isoformat() / "receipt.json").exists()


def test_future_quote_preserved_but_invisible(bundle):
    src, root, _, day = bundle
    part = src / "part-0000.jsonl.gz"
    rows = [json.loads(line) for line in native.gzip.decompress(part.read_bytes()).splitlines()]
    for row in rows:
        row[0] = (BASE + 290000) * 1000000
    data = native.gzip.compress(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    part.write_bytes(data)
    manifest = src / "manifest.json"
    meta = json.loads(manifest.read_bytes())
    meta["parts"][0].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    meta["stats"]["future"] = 2
    manifest.write_text(json.dumps(meta))
    report = native.archive(*bundle, digest(src))
    assert report["future_symbols"] == [SYMBOLS[0]]
    assert report["received_by_cutoff"]["09:20:15"] == 0
    assert pl.read_parquet(root / day.isoformat() / "quotes.parquet").height == 5


@pytest.mark.parametrize("failure", ["fsync", "unlink"])
def test_published_but_unconfirmed(bundle, failure, monkeypatch):
    src, root, _, day = bundle
    receipt = root / day.isoformat() / "receipt.json"
    sync = native._sync

    def sync_fault(path):
        if receipt.exists():
            raise OSError("sync failed")
        sync(path)

    def unlink_fault(path):
        raise OSError("cleanup failed")

    if failure == "fsync":
        monkeypatch.setattr(native, "_sync", sync_fault)
    else:
        monkeypatch.setattr(native.Path, "unlink", unlink_fault)
    with pytest.raises(native.PublishedUnconfirmedError, match="禁止重放"):
        native.archive(*bundle, digest(src))
    assert json.loads(receipt.read_bytes())["rows"] == 5
    assert receipt.samefile(receipt.with_suffix(".tmp"))
    with pytest.raises(FileExistsError):
        native.archive(*bundle, digest(src))


def test_out_of_order_same_time_is_adjacent_not_historical_max(bundle):
    src, _, _, _ = bundle
    part = src / "part-0000.jsonl.gz"
    first, second = [json.loads(line) for line in native.gzip.decompress(part.read_bytes()).splitlines()]
    second[2]["time"] -= 1
    data = native.gzip.compress(b"".join(json.dumps(row).encode() + b"\n" for row in [first, second, second]))
    part.write_bytes(data)
    manifest = src / "manifest.json"
    meta = json.loads(manifest.read_bytes())
    meta["parts"][0].update(bytes=len(data), rows=3, sha256=hashlib.sha256(data).hexdigest())
    meta["stats"].update(rows=6, disorder=2)
    manifest.write_text(json.dumps(meta))
    report = native.archive(*bundle, digest(src))
    assert report["adjacent_same_timestamp"] == 1
    assert report["visible"]["09:20:15"] == 1


def test_observation_change_blocks_publication(bundle):
    src, root, _, day = bundle

    def reject():
        raise ValueError("observation changed")

    with pytest.raises(ValueError, match="observation changed"):
        native.archive(*bundle, digest(src), before_publish=reject)
    assert not (root / day.isoformat() / "receipt.json").exists()
    assert (root / day.isoformat() / "raw" / "manifest.json").is_file()
