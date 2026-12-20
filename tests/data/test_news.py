import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from qsys.data.news import __main__ as cli
from qsys.data.news.feed import parse
from qsys.data.news.models import Submission
from qsys.data.news.store import clock, database, publish, writer

LINK = "https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966084.html"
RAW = "2026-12-15 10:00:05"


def article(revision=1, **extra):
    return Submission.model_validate(dict(title="经济数据", category="宏观", stage="数据发布",
                                          published="2026-12-15", revision=revision, link=LINK) | extra)


def rss(title="数据", link=LINK, raw=RAW):
    return (f"<rss><channel><item><title>{title}</title><link>{link}</link>"
            f"<pubDate>{raw}</pubDate></item></channel></rss>").encode()


def test_parse_precision_and_rejection():
    item, raw = parse("release", rss())[0]
    assert raw == RAW and item.published == "2026-12-15"
    assert item.important_reason and not item.symbols
    link = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"
    at = "Wed, 9 Dec 2026 19:00:00 GMT"
    assert parse("fed", rss(link=link, raw=at))[0][0].published == "2026-12-09T19:00:00+00:00"
    for bad in [b"<rss/>", b"<!DOCTYPE rss>" + rss(), rss(link=link), rss(title=""),
                rss(title="<x>"*25 + "a" + "</x>"*25), rss(raw="invalid")]:
        with pytest.raises(ValueError):
            parse("release", bad)


@pytest.mark.parametrize("link", ["https://www.stats.gov.cn.evil.net/x.htm",
                                  "https://www.stats.gov.cn:443/x.htm", "javascript:alert(1)",
                                  LINK + "?id=1", LINK.replace("sj/", "../"), LINK.replace("https", "http")])
def test_link(link):
    with pytest.raises(ValueError):
        article(link=link)


def test_history_duplicate_rollback_and_reinstatement(tmp_path):
    with writer(tmp_path.resolve()) as db:
        def save(*items):
            return publish(db, "manual", [(x, x.published) for x in items], clock())

        assert save(article()) == 1
        assert save(article()) == 0
        assert save(article(2, title="纠正")) == 1
        for rev in (1, 2):
            with pytest.raises(ValueError):
                save(article(link=LINK.replace("1966084", "123")), article(rev))
        assert save(article(3, withdrawn=True)) == 1
        with pytest.raises(ValueError):
            save(article(4))
        assert save(article(4, withdrawn=False)) == 1
        rows = db.execute("SELECT link,first_received,received,available,body FROM editions ORDER BY id").fetchall()
        assert len(rows) == 4 and {x[0] for x in rows} == {LINK}
        assert len({x[1] for x in rows}) == 1
        assert all(x[1] <= x[2] <= x[3] for x in rows)
        assert [json.loads(x[-1])["withdrawn"] for x in rows] == [False, False, True, False]
        db.execute("""CREATE TRIGGER stop BEFORE INSERT ON editions WHEN NEW.revision=5
                      BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            save(article(link=LINK.replace("1966084", "123")), article(5))
        assert db.execute("SELECT count(*) FROM editions").fetchone()[0] == 4


def test_outage_and_backfill(tmp_path, monkeypatch):
    with writer(tmp_path.resolve()) as db:
        for title, count in [("A", 1), ("B", 1), ("A", None), ("B", 0)]:
            monkeypatch.setattr(cli, "download", lambda _: rss(title))
            assert cli.ingest(db, "release") == count
        monkeypatch.setattr(cli, "download", lambda _: b"<rss>")
        assert cli.ingest(db, "release") is None
        success, error = db.execute("SELECT success,error FROM checks").fetchone()
        assert error == "ParseError" and success
        assert db.execute("SELECT count(*) FROM editions").fetchone()[0] == 2


def test_private_root_and_lock(tmp_path):
    root = tmp_path.resolve()
    with writer(root):
        with pytest.raises(BlockingIOError):
            with writer(root):
                pytest.fail("重复写者不应取得目录锁")
    db = database(root, writing=False)
    alias = root / "alias"
    alias.symlink_to(root)
    with pytest.raises(ValueError):
        database(alias, writing=False)
    os.link(db, root / "news.sqlite3-wal")
    with pytest.raises(ValueError):
        database(root, writing=True)


def test_manual_cli(tmp_path):
    def run(value):
        return subprocess.run([sys.executable, "-m", "qsys.data.news", "--root", str(tmp_path.resolve()), "manual"],
                              input=value, capture_output=True, text=True, cwd=tmp_path,
                              env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")})
    assert run("[" + article().model_dump_json() + "]").stdout.strip() == "manual 新增版本 1"
    bad = run('[{"title":"private","title":"other"}]')
    assert bad.returncode and "private" not in bad.stderr


def test_annotation_and_rss_are_independent(tmp_path):
    with writer(tmp_path.resolve()) as db:
        event = article(topics=["消费"])
        publish(db, "manual", [(event, event.published)], clock())
        assert publish(db, "release", parse("release", rss()), clock()) == 1
        assert publish(db, "release", parse("release", rss()), clock()) == 0
        assert db.execute("SELECT count(DISTINCT channel) FROM editions").fetchone()[0] == 2


def test_unmanaged_database_rejected(tmp_path):
    root = tmp_path.resolve()
    file = root / "news.sqlite3"
    file.write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        with writer(root):
            pytest.fail("非受管库")
    assert file.read_bytes() == b"not a database"


def test_reject_older_publication_and_clock_regression(tmp_path):
    with writer(tmp_path.resolve()) as db:
        batch = parse("release", rss())
        publish(db, "release", batch, clock())
        earlier = clock()
        publish(db, "release", batch, clock())
        with pytest.raises(ValueError, match="时钟回退"):
            publish(db, "release", parse("release", rss("新")), earlier)
        with pytest.raises(ValueError, match="来源发布时间回退"):
            publish(db, "release", parse("release", rss("旧", raw="2026-12-14 08:00:00")), clock())
        with pytest.raises(ValueError, match="来源发布时间回退"):
            publish(db, "release", parse("release", rss("日内回退", raw="2026-12-15 08:00:00")), clock())
        assert db.execute("SELECT max(revision) FROM editions").fetchone()[0] == 1


def test_redirect_rejected_before_body(monkeypatch):
    import requests

    class Redirect(requests.Response):
        @property
        def content(self):
            pytest.fail("不读取重定向正文")

    redirect = Redirect()
    redirect.status_code = 302
    redirect.headers["Location"] = LINK
    redirect.raw = open(os.devnull, "rb")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: redirect)
    with pytest.raises(ValueError, match="非完整"):
        cli.download("release")
    assert redirect.raw.closed


def test_release_and_revision_as_of_receipt(tmp_path):
    received = "2024-01-01T16:00:00.000000+00:00"
    with writer(tmp_path.resolve()) as db:
        for fields in (dict(published="2024-01-03"), dict(published="2024-01-02T00:00:01+08:00"),
                       dict(published="2024-01-02", revised="2024-01-01T16:01Z")):
            with pytest.raises(ValueError, match="晚于接收"):
                publish(db, "manual", [(article(**fields), RAW)], received)
        assert db.execute("SELECT count(*) FROM editions").fetchone()[0] == 0
        same_day = article(published="2024-01-02", scheduled="2099-01-01")
        assert publish(db, "manual", [(same_day, RAW)], received) == 1


@pytest.mark.parametrize("stamp", ["9999-12-31T23:59:59Z", "0001-01-01T00:00:00+14:00"])
def test_reject_unrepresentable_schedule(stamp):
    with pytest.raises(ValueError, match="超出支持范围"):
        article(scheduled=stamp)
