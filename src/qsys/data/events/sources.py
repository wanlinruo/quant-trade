"""只处理公开日期批次。不将结构化行推定为公告、实施量或撤稿。"""
from collections import defaultdict
from datetime import date, timedelta
import hashlib
import json
import re

import requests

from qsys.data.providers.tushare_client import API

from .models import EventBatch

SOURCES = {
    "stk_holdertrade": ("股东变动", "in_de,change_vol,begin_date,close_date,cur_stage,holder_name", 3000),
    "share_float": ("解禁", "float_date,float_share,holder_name,share_type", 10000),
    "repurchase": ("回购", "end_date,proc,exp_date,vol,amount", 2000),
    "forecast": ("业绩预告", "end_date,type,p_change_min,p_change_max,update_flag", 3500),
    "express": ("业绩快报", "end_date,revenue,n_income,update_flag", 1000),
}

PAGED_SOURCES = {"share_float": 5}


STAGES = {
    "repurchase": {"预案", "股东大会通过", "董事会通过", "实施", "完成", "停止", "终止", "取消", "股东大会否决"},
    "forecast": {"预增", "预减", "略增", "略减", "续盈", "续亏", "首亏", "扭亏", "减亏", "增亏", "不确定"},
}


class Unavailable(Exception):
    """仅含内部固定原因，上游正文和请求体不进入日志。"""


def safe_reason(exc):
    reasons = {"权限不足", "网络异常", "访问失败", "接口拒绝", "字段不符", "缺失或可能截断",
               "行宽异常", "公告日期错位", "行情批次缺失", "行情错日或重复", "交易日历不完整",
               "交易日或规则不足", "基准缺失或不连续", "披露线索无效", "无完整行情窗口"}
    return str(exc) if isinstance(exc, Unavailable) and str(exc) in reasons else "格式异常"


def fetch(session, token, name, params, fields, cap, *, max_pages=1, pause=None):
    if type(cap) is not int or cap < 1 or type(max_pages) is not int or max_pages < 1:
        raise Unavailable("缺失或可能截断")
    if max_pages > 1 and ("limit" in params or "offset" in params):
        raise Unavailable("缺失或可能截断")
    keys = fields.split(",")
    all_rows = []
    seen_rows = set()
    offset = 0
    for page in range(max_pages):
        req_params = {**params, "limit": cap, "offset": offset} if max_pages > 1 else params
        try:
            with session.post(API, json=dict(api_name=name, token=token, params=req_params, fields=fields),
                              timeout=(5, 15), allow_redirects=False) as response:
                if response.status_code != 200:
                    raise Unavailable("网络异常")
                result = response.json()
        except (requests.RequestException, ValueError):
            raise Unavailable("访问失败") from None
        if not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0:
            raise Unavailable("权限不足" if isinstance(result, dict) and result.get("code") == 40203 else "接口拒绝")
        data = result.get("data")
        if not isinstance(data, dict) or data.get("fields") != keys:
            raise Unavailable("字段不符")
        rows = data.get("items")
        has_more = data.get("has_more")
        if not isinstance(rows, list) or type(has_more) is not bool:
            raise Unavailable("缺失或可能截断")
        if max_pages == 1:
            if has_more is not False or len(rows) >= cap:
                raise Unavailable("缺失或可能截断")
            if not all(isinstance(r, list) and len(r) == len(keys) for r in rows):
                raise Unavailable("行宽异常")
            return [dict(zip(keys, row, strict=True)) for row in rows]
        if page > 0 and not rows:
            raise Unavailable("缺失或可能截断")
        if has_more:
            if not rows or len(rows) > cap or page + 1 >= max_pages:
                raise Unavailable("缺失或可能截断")
        elif len(rows) >= cap:
            raise Unavailable("缺失或可能截断")
        if not all(isinstance(r, list) and len(r) == len(keys) for r in rows):
            raise Unavailable("行宽异常")
        page_rows = [dict(zip(keys, row, strict=True)) for row in rows]
        if page_rows:
            try:
                page_keys = [json.dumps(r, sort_keys=True, allow_nan=False) for r in page_rows]
            except (TypeError, ValueError):
                raise Unavailable("缺失或可能截断") from None
            if any(k in seen_rows for k in page_keys):
                raise Unavailable("缺失或可能截断")
            seen_rows.update(page_keys)
        all_rows.extend(page_rows)
        if has_more:
            offset += len(page_rows)
            if pause is not None:
                pause()
            continue
        return all_rows
    raise Unavailable("缺失或可能截断")


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("缺失日期")
    return date.fromisoformat(value).isoformat()


def digest(rows):
    # 保留重复行的重数，忽略上游排序；不向页面返回股东名称。
    body = sorted(json.dumps(r, sort_keys=True, allow_nan=False) for r in rows)
    return hashlib.sha256(json.dumps(body).encode()).hexdigest()


def group(source, stamp, rows):
    groups = defaultdict(list)
    rejected = 0
    for row in rows:
        if row["ann_date"] != stamp:
            raise Unavailable("公告日期错位")
        symbol = row["ts_code"]
        if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol):
            rejected += 1
            continue
        kind = SOURCES[source][0]
        stage, action, period = "", None, None
        try:
            if source == "share_float":
                action = day(row["float_date"])
                stage = "流通日期 · 非卖出"
            elif source == "stk_holdertrade":
                kind = {"IN": "增持", "DE": "减持"}[row["in_de"]]
                stage = {"预案": "预案 · 不代表已实施", "实施": "实施记录"}[row["cur_stage"]]
                begin = day(row["begin_date"]) if row.get("begin_date") not in (None, "") else ""
                end = day(row["close_date"]) if row["close_date"] not in (None, "") else ""
                if begin and end and begin > end:
                    raise ValueError("期间倒置")
                period = f"{begin or '未知'} 至 {end or '未知'}" if begin or end else None
            else:
                period = None if source == "repurchase" and row["end_date"] in (None, "") else day(row["end_date"])
                stage = "报告期"
                if source in STAGES:
                    stage = row["proc" if source == "repurchase" else "type"]
                    if stage not in STAGES[source]:
                        raise ValueError("未知阶段")
        except (ValueError, TypeError, KeyError):
            rejected += 1
            continue
        groups[symbol, kind, stage, action, period].append(row)
    items = [dict(symbol=s, kind=k, stage=v, action=a, period=p, count=len(records),
                  fingerprint=digest(records)) for (s, k, v, a, p), records in groups.items()]
    return items, rejected


def collect_batches(query, anchor, previous, clock):
    old = {(b.source, b.announced): b for b in previous}
    for delta in range(7):
        announced = anchor - timedelta(days=delta)
        stamp = announced.strftime("%Y%m%d")
        for source, (label, fields, cap) in SOURCES.items():
            last = old.get((source, announced))
            try:
                rows = query(source, {"ann_date": stamp}, "ts_code,ann_date," + fields, cap)
                fingerprint = digest(rows)
                items, rejected = group(source, stamp, rows)
                if rejected and last and last.items and not items:
                    yield last.model_copy(update={"error": "整批隔离，保留上次结果"})
                    continue
                now = clock()
                same = last and last.fingerprint == fingerprint
                yield EventBatch(source=source, label=label, announced=announced,
                                 received=now, changed=last.changed if same else now,
                                 revision=(last.revision if last else 0) + (0 if same else 1),
                                 fingerprint=fingerprint, error="部分或全部行隔离" if rejected else None,
                                 rejected=rejected, items=items)
            except Exception as exc:  # 来源独立隔离，异常正文不得进入页面或日志
                reason = safe_reason(exc)
                if last:
                    yield last.model_copy(update={"error": reason})
                else:
                    yield EventBatch(source=source, label=label, announced=announced,
                                     received=None, changed=None, revision=0, fingerprint=None,
                                     error=reason, rejected=0, items=[])
