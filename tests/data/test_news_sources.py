from datetime import UTC, datetime, timedelta

import pytest

from qsys.data.news.feed import parse
from qsys.data.news.store import writer, publish, clock
from qsys.webapp.queries.news import read_news


def policy(url="./202612/content_123.htm", day="2024-12-01", title="国务院发布"):
    return (f'<html><div class="item item03"><div class="list fl"><ul><li>'
            f'<a href="{url}">{title}</a><span>{day}</span>'
            '</li></ul></div></div></html>').encode()


def feed(section, title="Official", time="20:30:00"):
    return (f"<rss><channel><item><title>{title}</title><link>https://www.federalreserve.gov/"
            f"newsevents/pressreleases/{section}20241212a.htm</link>"
            f"<pubDate>Thu, 12 Dec 2024 {time} GMT</pubDate></item></channel></rss>").encode()


@pytest.mark.parametrize("channel", ["gov", "bcreg", "enforcement"])
def test_source_versions_and_scope(channel, tmp_path):
    root = tmp_path.resolve()
    if channel == "gov":
        original = policy()
        corrected = policy(title="政策更正")
        early = policy(day="2024-11-30", title="政策回退")
        wrong = policy("https://www.gov.cn.evil.net/zhengce/202612/content_123.htm")
    else:
        original = feed(channel)
        corrected = feed(channel, title="New title")
        early = feed(channel, time="19:00:00")
        wrong = feed("monetary")
    with writer(root) as db:
        def save(raw):
            return publish(db, channel, parse(channel, raw), clock())
        assert save(original) == 1
        assert save(original) == 0
        assert save(corrected) == 1
        with pytest.raises(ValueError):
            save(early)
        with pytest.raises(ValueError):
            save(wrong)
        assert db.execute("SELECT count(*),max(revision) FROM editions").fetchone() == (2, 2)
    edition = read_news(root, None).items[0]
    assert edition.channel == channel
    if channel == "gov":
        assert edition.article.stage == "政策索引"
        assert edition.article.link == "https://www.gov.cn/zhengce/202612/content_123.htm"
        assert edition.article.title == "政策更正"
    else:
        assert edition.article.published == "2024-12-12T20:30:00+00:00"
        assert edition.article.title == "New title"
        with pytest.raises(ValueError):
            parse("fed", original)


@pytest.mark.parametrize("raw", [policy()[:-8], policy(title="<b>冒充</b>"), policy(day="2024-02-30"),
                                 policy("./../202612/content_123.htm"), policy("//www.gov.cn/a.htm"),
                                 policy() + policy(), b"<html></html>"])
def test_policy_rejects_untrusted_or_incomplete(raw):
    with pytest.raises(ValueError):
        parse("gov", raw)


def test_interruption_outlives_metrics_window_and_running_retry(tmp_path):
    root = tmp_path.resolve()
    now = datetime.now(UTC)
    old = (now - timedelta(days=10)).isoformat(timespec="microseconds")
    with writer(root) as db, db:
        db.execute("INSERT INTO checks VALUES('fed',?,?,NULL)", (old, old))
        for channel in ("fed", "gov"):
            for days in (8, 0):
                db.execute("INSERT INTO polls(started,channel) VALUES(?,?)",
                           ((now - timedelta(days=days)).isoformat(timespec="microseconds"), channel))
    health = {item.channel: item for item in read_news(root, None).health}
    assert health["fed"].state == health["gov"].state == "error"
    assert health["gov"].success is None
    assert health["fed"].seven_days.cycles == 1
    assert health["fed"].seven_days.completed == 0
    with writer(root) as db:
        publish(db, "gov", parse("gov", policy()), clock())
    assert next(h for h in read_news(root, None).health if h.channel == "gov").state == "ok"


@pytest.mark.parametrize("channel", ["fed", "bcreg", "enforcement"])
def test_reject_multiple_time_zones(channel):
    section = "monetary" if channel == "fed" else channel
    with pytest.raises(ValueError, match="时区"):
        parse(channel, feed(section, time="21:00:00 +0800"))
