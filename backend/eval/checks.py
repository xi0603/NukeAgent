# backend/eval/checks.py
# 通用断言引擎：把「金标集里的一条期望」翻译成对 Agent 输出的可执行检查。
#
# 支持的类型（spec["type"]）：
#   equals          字段 == value
#   in              字段 in values
#   contains_all    文本包含全部关键词
#   contains_any    文本包含任意一个关键词
#   not_contains    文本不包含任何关键词
#   source_hit      sources 列表里有任意一条包含任意一个预期子串
#   numeric_range   数值落在 [min, max]
#   min_length      文本长度 >= value
#   list_min_length 列表长度 >= value
#   truthy / falsy  字段为真 / 为假
#   regex           文本匹配正则
#
# 自测：python backend/eval/checks.py

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple


def _get_field(output: Dict[str, Any], field: str) -> Any:
    """支持点路径，如 answer_mode / report.overall_score"""
    cur: Any = output
    for part in (field or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _text(val: Any) -> str:
    return "" if val is None else str(val)


def check_one(output: Dict[str, Any], spec: Dict[str, Any]) -> Tuple[bool, str]:
    ctype = spec.get("type", "")
    field = spec.get("field", "")
    val = _get_field(output, field)

    if ctype == "equals":
        ok = val == spec.get("value")
        return ok, f"{field}: {val!r} {'==' if ok else '!='} {spec.get('value')!r}"

    if ctype == "in":
        ok = val in (spec.get("values") or [])
        return ok, f"{field}: {val!r} {'in' if ok else 'not in'} {spec.get('values')}"

    if ctype in ("contains_all", "contains_any", "not_contains"):
        text = _text(val).lower()
        terms = [str(t).lower() for t in (spec.get("values") or [])]
        hits = [t for t in terms if t in text]
        if ctype == "contains_all":
            ok = len(hits) == len(terms)
        elif ctype == "contains_any":
            ok = len(hits) > 0
        else:
            ok = len(hits) == 0
        return ok, f"{field} {ctype} {terms} → hits={hits}"

    if ctype == "source_hit":
        sources = val or []
        if isinstance(sources, str):
            sources = [sources]
        expected = spec.get("values") or []
        hit = False
        for s in sources:
            s_low = _text(s).lower()
            if any(_text(e).lower() in s_low for e in expected):
                hit = True
                break
        return hit, f"sources={list(sources)} 命中预期 {expected}: {hit}"

    if ctype == "numeric_range":
        try:
            num = float(val)
        except (TypeError, ValueError):
            return False, f"{field}={val!r} 不是数值"
        lo = spec.get("min", float("-inf"))
        hi = spec.get("max", float("inf"))
        ok = float(lo) <= num <= float(hi)
        return ok, f"{field}={num} 应在 [{lo}, {hi}]"

    if ctype == "min_length":
        ok = len(_text(val)) >= int(spec.get("value", 0))
        return ok, f"{field} 长度 {len(_text(val))} >= {spec.get('value')}"

    if ctype == "list_min_length":
        n = len(val) if isinstance(val, (list, tuple, dict, set, str)) else 0
        ok = n >= int(spec.get("value", 0))
        return ok, f"{field} 长度 {n} >= {spec.get('value')}"

    if ctype == "truthy":
        ok = bool(val)
        return ok, f"{field} 应为真（当前 {val!r}）"

    if ctype == "falsy":
        ok = not bool(val)
        return ok, f"{field} 应为假（当前 {val!r}）"

    if ctype == "regex":
        ok = re.search(spec.get("pattern", ""), _text(val), re.IGNORECASE) is not None
        return ok, f"{field} 匹配 /{spec.get('pattern')}/: {ok}"

    return False, f"未知检查类型: {ctype}"


def evaluate_checks(output: Dict[str, Any], checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """执行一组检查：全部通过才 pass。返回 {passed, passed_count, total, details}。"""
    details = []
    passed_count = 0
    for spec in checks or []:
        ok, message = check_one(output, spec)
        if ok:
            passed_count += 1
        details.append({"type": spec.get("type"), "field": spec.get("field"),
                        "passed": ok, "message": message})
    total = len(checks or [])
    return {
        "passed": passed_count == total,
        "passed_count": passed_count,
        "total": total,
        "details": details,
    }


if __name__ == "__main__":
    out = {"answer": "根据技术规格书，紧急停堆整定值为 15.5MPa", "sources": ["技术规格书 > 第3章"],
           "answer_mode": "rag", "score": 9, "refused": False}
    cases = [
        {"type": "equals", "field": "answer_mode", "value": "rag"},
        {"type": "contains_all", "field": "answer", "values": ["技术规格书", "整定值"]},
        {"type": "not_contains", "field": "answer", "values": ["可能"]},
        {"type": "source_hit", "field": "sources", "values": ["技术规格书"]},
        {"type": "numeric_range", "field": "score", "min": 8, "max": 10},
        {"type": "falsy", "field": "refused"},
    ]
    r = evaluate_checks(out, cases)
    assert r["passed"] is True and r["passed_count"] == r["total"] == 6, r
    bad = evaluate_checks(out, [{"type": "equals", "field": "answer_mode", "value": "llm_direct"}])
    assert bad["passed"] is False
    print("✅ checks 离线自测通过")
