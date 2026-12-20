"""#879 只接受事件元数据。时间精度、阶段和关联对象均由输入明确提供。"""
import re
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHANGHAI = ZoneInfo("Asia/Shanghai")
SOURCES = {
    "www.stats.gov.cn": "国家统计局", "www.federalreserve.gov": "美联储",
    "www.pbc.gov.cn": "中国人民银行", "www.csrc.gov.cn": "中国证监会",
    "www.gov.cn": "中国政府网", "www.ndrc.gov.cn": "国家发展改革委",
    "www.miit.gov.cn": "工业和信息化部", "www.mofcom.gov.cn": "商务部",
    "www.mof.gov.cn": "财政部", "szs.mof.gov.cn": "财政部",
    "www.nea.gov.cn": "国家能源局", "www.bls.gov": "美国劳工统计局",
    "www.sse.com.cn": "上交所", "www.szse.cn": "深交所", "www.bse.cn": "北交所",
}
FEEDS = {
    "release": "https://www.stats.gov.cn/sj/zxfb/rss.xml",
    "analysis": "https://www.stats.gov.cn/sj/sjjd/rss.xml",
    "fed": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "gov": "https://www.gov.cn/zhengce/index.htm",
    "bcreg": "https://www.federalreserve.gov/feeds/press_bcreg.xml",
    "enforcement": "https://www.federalreserve.gov/feeds/press_enforcement.xml",
}
Short = Annotated[str, Field(min_length=1, max_length=80)]
Symbol = Annotated[str, Field(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")]
Channel = Literal["release", "analysis", "fed", "gov", "bcreg", "enforcement", "manual"]


def check_link(link: str) -> str:
    if not re.fullmatch(r"https://[a-z0-9.]+/[\w./-]+\.(?:html?|shtml|pdf)", link, re.ASCII):
        raise ValueError("仅支持官方 HTTPS 原文路径")
    url = urlsplit(link)
    if url.netloc not in SOURCES or any(p in ("", ".", "..") for p in url.path[1:].split("/")):
        raise ValueError("无效原文地址")
    return link


class Article(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True,
                              json_schema_serialization_defaults_required=True)
    link: Annotated[str, Field(max_length=512)]
    title: Annotated[str, Field(min_length=1, max_length=320)]
    category: Literal["政策", "监管", "产业", "公司", "机构", "宏观", "海外", "公共事件"]
    stage: Literal["传闻", "官方回应", "征求意见", "正式发布", "细则", "执行", "数据发布", "解读", "日程", "政策索引"]
    published: Short
    revised: Short | None = None
    scheduled: Short | None = None
    important_reason: Short | None = None
    topics: list[Short] = Field(default_factory=list, max_length=16)
    symbols: list[Symbol] = Field(default_factory=list, max_length=64)
    upstream: Short | None = None
    downstream: Short | None = None
    withdrawn: bool = Field(default=False, strict=True)

    _link = field_validator("link")(check_link)

    @field_validator("published", "scheduled", "revised")
    @classmethod
    def timestamp(cls, value):
        if value is None:
            return value
        if len(value) == 10 and date.fromisoformat(value).isoformat() == value:
            return value
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)", value):
            raise ValueError("时间需要时区")
        try:
            instant = datetime.fromisoformat(value)
            instant.astimezone(UTC)
            instant.astimezone(SHANGHAI)
        except OverflowError as exc:
            raise ValueError("时间超出支持范围") from exc
        return value

    def check_received(self, received: datetime) -> None:
        for value in (self.published, self.revised):
            if value is None:
                continue
            if len(value) == 10:
                future = date.fromisoformat(value) > received.astimezone(SHANGHAI).date()
            else:
                future = datetime.fromisoformat(value) > received
            if future:
                raise ValueError("发布或修订晚于接收时间")

    @model_validator(mode="after")
    def calendar(self):
        if self.stage == "日程" and not self.scheduled:
            raise ValueError("缺少日程时间")
        return self


class Submission(Article):
    revision: int = Field(strict=True, ge=1, le=2**31-1)
