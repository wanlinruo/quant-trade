"""中国政府网「最新政策」索引。只解析本域链接、原题和日级日期。"""
from html.parser import HTMLParser
import re

from .models import Article


class _Index(HTMLParser):
    def __init__(self):
        super().__init__()
        self.state = "before"
        self.items = []
        self.title = ""
        self.date = ""
        self.link = ""

    def handle_starttag(self, tag, attrs):
        if tag == "div" and dict(attrs).get("class") == "item item03":
            if self.state != "before":
                raise ValueError("政策列表不唯一")
            self.state = "container"
        elif self.state in ("before", "done"):
            return
        elif self.state == "container" and tag == "div" and dict(attrs).get("class") == "list fl":
            self.state = "list"
        elif self.state == "list" and tag == "ul":
            self.state = "items"
        elif self.state == "items" and tag == "li":
            self.state = "item"
            self.title = self.date = ""
        elif self.state == "item" and tag == "a":
            hrefs = [v for k, v in attrs if k == "href"]
            if len(hrefs) != 1 or not hrefs[0]:
                raise ValueError("政策原文地址缺失")
            link = hrefs[0]
            if link.startswith("./"):
                link = "https://www.gov.cn/zhengce/" + link[2:]
            if not re.fullmatch(r"https://www\.gov\.cn/zhengce/(content/)?[0-9]{6}/content_[0-9]+\.htm", link):
                raise ValueError("政策原文越界")
            self.link = link
            self.state = "title"
        elif self.state == "dated" and tag == "span":
            self.state = "date"
        else:
            raise ValueError("政策列表结构变化")

    def handle_data(self, data):
        if self.state == "title":
            self.title += data
        elif self.state == "date":
            self.date += data
        elif self.state not in ("before", "done") and data.strip():
            raise ValueError("未知政策字段")

    def handle_endtag(self, tag):
        if self.state in ("before", "done"):
            return
        if self.state == "title" and tag == "a":
            self.state = "dated"
        elif self.state == "date" and tag == "span":
            self.state = "complete"
        elif self.state == "complete" and tag == "li":
            stamp = self.date.strip()
            if len(stamp) != 10 or len(self.items) >= 50:
                raise ValueError("政策日期或条数异常")
            item = Article(title=self.title.strip(), link=self.link, published=stamp,
                           category="政策", stage="政策索引")
            self.items.append((item, stamp))
            self.state = "items"
        elif self.state == "items" and tag == "ul":
            self.state = "done"
        else:
            raise ValueError("政策字段未闭合")


def parse_policy(text):
    if len(text) > 500000 or "\0" in text or "</html>" not in text.lower():
        raise ValueError("政策索引不完整")
    parser = _Index()
    try:
        parser.feed(text)
        parser.close()
    except AssertionError as exc:
        raise ValueError("政策索引格式异常") from exc
    if parser.state != "done" or not parser.items:
        raise ValueError("政策索引缺失")
    return parser.items
