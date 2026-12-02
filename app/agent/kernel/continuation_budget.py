"""纯累计预算计算；前台、签名续行与显式任务恢复共用同一扣费规则。"""
from __future__ import annotations


BUDGET_COUNTERS = ("model", "tool", "token")


def active_remaining(budget, now):
    since = budget.get("active_since")
    spent = budget.get("active_spent", 0) + (max(0, now - since) if since is not None else 0)
    limit = budget.get("active_limit")
    return None if limit is None else max(0, limit - spent)


def reserve_budget_values(budget, value, now):
    """先扣后请求，不退款；旧有限上限只能收紧，缺失历史成本不补造。"""
    updated = dict(budget)
    for kind in (*BUDGET_COUNTERS, "active"):
        key = kind + "_limit"
        limits = [v for v in (updated.get(key), value.get(key)) if v is not None]
        updated[key] = min(limits) if limits else None
    # 新预算保留前台max_tool_calls的业务调用口径；旧签名记录不追溯减去发现次数。
    if "discovery_spent" in updated:
        updated["discovery_spent"] += value.get("discovery_spent", 0)
    for kind in BUDGET_COUNTERS:
        key, limit = kind + "_spent", updated[kind + "_limit"]
        amount = value.get(key, 0)
        if type(amount) is not int or amount < 0:
            raise ValueError("invalid budget debit")
        spent = updated.get(key, 0) + amount
        counted = spent - (updated.get("discovery_spent", 0) if kind == "tool" else 0)
        if amount and limit is not None and counted > limit:
            raise ValueError(kind + "_budget_exceeded")
        updated[key] = spent
    since = updated.get("active_since")
    updated["active_spent"] = updated.get("active_spent", 0) + value.get("active_spent", 0) + (max(0, now - since) if since is not None else 0)
    updated["active_since"] = None if value.get("stop") else now
    if not value.get("stop") and active_remaining(updated, now) == 0:
        raise ValueError("active_time_budget_exceeded")
    budget.update(updated)


def exhausted(budget, now):
    return active_remaining(budget, now) == 0 or any(
        budget.get(kind + "_limit") is not None and budget.get(kind + "_spent", 0)
        - (budget.get("discovery_spent", 0) if kind == "tool" else 0) >= budget[kind + "_limit"]
        for kind in BUDGET_COUNTERS)
