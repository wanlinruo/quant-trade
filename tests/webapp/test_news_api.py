import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient

from qsys.data.news import store
from qsys.data.news.models import Article, Submission
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.queries.news import read_news
from qsys.webapp.contracts.news import NewsUnavailable

LINK = "https://www.stats.gov.cn/sj/zxfb/202412/t20241215_1966084.html"


def client(root):
    return TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None), news_root=root)))


def item(**changes):
    fields = dict(title="旧数据", category="宏观", stage="数据发布", published="2024-12-15", link=LINK)
    return (Submission if "revision" in changes else Article).model_validate(fields | changes)


def test_replay_visible_versions(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    def save(channel, article, at):
        stamp = f"2024-12-{at}:00.000000+00:00"
        monkeypatch.setattr(store, "clock", lambda: stamp)
        with store.writer(root) as db:
            store.publish(db, channel, [(article, "2024-12-15 00:00:00")], stamp)

    save("release", item(), "16T15:59")
    save("manual", item(revision=1, title="更正", scheduled="2024-12-25"), "16T16:00")
    save("manual", item(revision=2, withdrawn=True), "17T16:00")
    save("release", item(title="不能恢复"), "18T16:00")
    with client(root) as c:
        def history(day):
            response = c.get(f"/api/app/news?day=2024-12-{day}")
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["health"] == []
            return response.json()
        assert history(15)["items"] == []
        assert history(16)["items"][0]["article"]["title"] == "旧数据"
        assert history(17)["calendar"][0]["article"]["title"] == "更正"
        assert history(18)["calendar"] == []
        now = c.get("/api/app/news")
        assert LINK not in now.text and "不能恢复" not in now.text
        assert [e["article"] for e in now.json()["items"]] == [None]
        assert all(h["state"] == "stale" for h in now.json()["health"])
        for bad in ("day=bad", "day=2999-01-01", "day=20241217", "day=2024-12-17&day=2024-12-17",
                    "symbol=600000.SH", "day=2024-12-17&time=09"):
            assert "reason" in c.get("/api/app/news?" + bad).json()
        assert c.post("/api/app/news").status_code == 405


def test_read_only_and_failures(tmp_path):
    root = tmp_path.resolve()
    assert isinstance(read_news(None, None), NewsUnavailable)
    assert isinstance(read_news(root, None), NewsUnavailable)
    assert not list(root.iterdir())
    with store.writer(root) as db:
        assert isinstance(read_news(root, None), NewsUnavailable)
        store.failed(db, "fed", "内部错误")
    path = root / "news.sqlite3"
    before = path.read_bytes()
    result = read_news(root, None)
    assert result.health[0].state == "error" and "内部错误" not in result.model_dump_json()
    assert before == path.read_bytes()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert isinstance(read_news(root, None), NewsUnavailable)
    assert list(root.iterdir()) == [path]
    path.write_bytes(b"broken")
    assert isinstance(read_news(root, None), NewsUnavailable)
    path.rename(root / "other")
    path.symlink_to(root / "other")
    assert isinstance(read_news(root, None), NewsUnavailable)


def test_calendar_beyond_feed_limit(tmp_path):
    root = tmp_path.resolve()
    with store.writer(root) as db:
        batch = [(item(link=LINK.replace("1966084", str(i)), scheduled="2099-01-01" if not i else None),
                  "2024-12-15 00:00:00") for i in range(501)]
        store.publish(db, "release", batch, store.clock())
    result = read_news(root, None)
    assert len(result.items) == 500 and result.truncated
    assert result.calendar[0].article.link == batch[0][0].link
    assert result.health[0].state == "ok"


def test_calendar_keeps_future_before_limit(tmp_path):
    root = tmp_path.resolve()
    with store.writer(root) as db:
        batch = [(item(link=LINK.replace("1966084", str(i)),
                       scheduled="2099-01-01" if i == 500 else "2024-12-16"), "2024-12-15") for i in range(501)]
        store.publish(db, "release", batch, store.clock())
    result = read_news(root, None)
    assert result.truncated and len(result.calendar) == 500
    assert result.calendar[0].article.scheduled == "2099-01-01"
