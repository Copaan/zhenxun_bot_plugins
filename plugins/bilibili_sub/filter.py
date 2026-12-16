"""目标级过滤只处理本次已经核实的事件，不再次查询上游。"""

from functools import lru_cache
import re

import regex

from .channels import InvalidAction
from .config import setting

FLAGS = ("dynamic", "video", "live", "at_dynamic", "at_video", "at_live", "forward")
RULES = ("include", "exclude")


@lru_cache(maxsize=256)
def _patterns(value: str):
    lines = value.splitlines()
    if len(lines) > 8:
        raise InvalidAction("每组最多填写 8 条匹配规则。")
    rules = []
    for line in lines:
        expr = line.strip()
        if not expr:
            continue
        label, sep, rest = expr.partition(":")
        field = {"title": "title", "body": "body"}.get(label.lower()) if sep else None
        if field:
            expr = rest.strip()
        if not expr or len(expr) > 120:
            raise InvalidAction("每条正则表达式须为 1 到 120 字符。")
        try:
            rules.append((field, regex.compile(expr, regex.IGNORECASE)))
        except (regex.error, OverflowError, RecursionError):
            raise InvalidAction("请检查包含或排除规则的正则语法。") from None
    return rules


def options(values: dict, season: bool, private: bool) -> dict:
    if not isinstance(values, dict) or values.keys() - set(FLAGS + RULES):
        raise InvalidAction("不支持的订阅选项。")
    data = {key: values.get(key, key == "forward") for key in FLAGS}
    if any(type(value) is not bool for value in data.values()):
        raise InvalidAction("请检查订阅开关。")
    for key in RULES:
        value = values.get(key, "")
        if not isinstance(value, str) or len(value) > 1000:
            raise InvalidAction("规则过长。")
        _patterns(value)
        data[key] = value
    if season:
        for key in ("dynamic", "at_dynamic", "live", "at_live"):
            data[key] = False
    if private:
        for key in ("at_dynamic", "at_video", "at_live"):
            data[key] = False
    return data


def matches(opts: dict, kind: str, payload: dict) -> bool:
    """校验推送范围；转发不合并成被转发的视频，投稿按视频开关。"""
    if not opts.get("video" if kind == "season" else kind):
        return False
    if payload["label"] == "转发" and not opts.get("forward", True):
        return False
    if kind == "live":
        return True
    title, body = payload.get("title", ""), payload.get("body", "")
    if setting("ENABLE_AD_FILTER") and (
        payload.get("ad")
        or re.search(
            r"(?:淘宝|京东|拼多多)(?:店铺|优惠券|下单)|(?:带货|购买|领券)(?:链接|地址)|"
            r"https?://(?:item\.taobao|item\.jd|s\.click\.taobao)\.com/",
            title + "\n" + body,
        )
    ):
        return False
    try:
        for name in RULES:
            rules = _patterns(opts.get(name, ""))
            if not rules:
                continue
            hit = any(
                pattern.search(
                    payload.get(field, "") if field else title + "\n" + body,
                    timeout=0.01,
                )
                for field, pattern in rules
            )
            if hit == (name == "exclude"):
                return False
    except TimeoutError:
        return False
    return True
