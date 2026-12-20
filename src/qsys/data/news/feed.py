"""受限 RSS 读取。仅解析固定渠道给出的标题、原文地址和原始发布时间。"""
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from io import StringIO
import re
import signal
import xml.etree.ElementTree as ET

import requests

from .models import Article, FEEDS

MAX_BYTES = 8 * 1024 * 1024


@contextmanager
def deadline():
    # 只在独立 CLI 主线程调用。覆盖慢速滴流、解析和连接阶段。
    def abort(*_):
        raise TimeoutError("采集总时限")

    old = signal.signal(signal.SIGALRM, abort)
    signal.alarm(60)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def check_response(response, **kwargs):
    # requests 即使禁用重定向也可能读取 302 的正文，须在构造 next 之前拒绝。
    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
        response.close()
        raise ValueError("非完整原始响应")


def download(channel: str) -> bytes:
    with requests.Session() as session:
        session.trust_env = False
        with session.get(FEEDS[channel], stream=True, allow_redirects=False, timeout=(6, 12),
                         hooks={"response": check_response}, headers={"Accept-Encoding": "identity"}) as response:
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise ValueError("响应过大")
            return bytes(body)


def parse(channel: str, body: bytes) -> list[tuple[Article, str]]:
    if len(body) > MAX_BYTES:
        raise ValueError("超长")
    text = body.decode("utf-8-sig")
    if channel == "gov":
        from .policy import parse_policy
        return parse_policy(text)
    if "<!DOCTYPE" in text or "<!ENTITY" in text or "\0" in text:
        raise ValueError("禁止 DTD")
    depth = nodes = 0
    parser = ET.iterparse(StringIO(text), events=("start", "end"))
    for event, _ in parser:
        depth += 1 if event == "start" else -1
        nodes += 1
        if depth > 24 or nodes > 100000:
            raise ValueError("异常 XML 结构")
    items = parser.root.findall("./channel/item")
    if parser.root.tag != "rss" or not 0 < len(items) <= 1000:
        raise ValueError("缺少完整 RSS")
    batch = []
    prefix = FEEDS[channel].rsplit("/", 1)[0] + "/"
    for item in items:
        if any(len(item.findall(key)) != 1 for key in ("link", "title", "pubDate")):
            raise ValueError("来源字段异常")
        link = item.findtext("link").strip()
        title = item.findtext("title").strip()
        raw = item.findtext("pubDate").strip()
        if len(raw) > 80:
            raise ValueError("无效时间")
        if channel in ("fed", "bcreg", "enforcement"):
            section = "monetary" if channel == "fed" else channel
            if not re.fullmatch(r"https://www\.federalreserve\.gov/newsevents/pressreleases/"
                                + section + r"[0-9]{8}[a-z]\.htm", link):
                raise ValueError("跨源")
            if not re.fullmatch(r"[A-Z][a-z]{2}, [0-9]{1,2} [A-Z][a-z]{2} [0-9]{4} "
                                r"[0-9]{2}:[0-9]{2}:[0-9]{2} GMT", raw):
                raise ValueError("时区未知")
            published = parsedate_to_datetime(raw).isoformat()
            category = "海外" if channel == "fed" else "监管"
            stage = "正式发布"
            reason = "美联储货币政策公告" if channel == "fed" else None
        else:
            if not link.startswith(prefix):
                raise ValueError("跨栏目")
            # #879 发现时分可能偏差 12 小时，不从 RSS 推断盘中可见性。
            published = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").date().isoformat()
            category = "宏观"
            stage = "解读" if channel == "analysis" else "数据发布"
            reason = "国家统计局数据发布" if channel == "release" else None
        batch.append((Article(link=link, title=title, category=category, stage=stage,
                              published=published, important_reason=reason), raw))
    return batch
