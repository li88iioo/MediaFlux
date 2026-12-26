"""纯累计预算计算；前台、签名续行与显式任务恢复共用同一扣费规则。"""
from __future__ import annotations


BUDGET_COUNTERS = ("model", "tool", "token")


def active_remaining(budget, now):
    since = budget.get("active_since")
    spent = budget.get("active_spent", 0) + (max(0, now - since) if since is not None else 0)
    limit = budget.get("active_limit")
    return None if limit is None else max(0, limit - spent)


def reserve_budget_values(budget, value, now):
    """请求前扣减额度；旧有限上限只能收紧，缺失历史成本不补造。"""
    updated = dict(budget)
    for kind in (*BUDGET_COUNTERS, "active"):
        key = kind + "_limit"
        limits = [v for v in (updated.get(key), value.get(key)) if v is not None]
        updated[key] = min(limits) if limits else None
    # 新预算保留前台max_tool_calls的业务调用口径；旧签名记录不追溯减去发现次数。
    if "discovery_spent" in updated:
        updated["discovery_spent"] += value.get("discovery_spent", 0)
    # 迟绑定前已经发出的模型请求属于事实，即使这会使旧任务超过上限。
    incurred = value.get("incurred_model")
    if incurred and incurred["turn_id"] != updated.get("incurred_model_turn_id"):
        for kind in ("model", "token"):
            key = kind + "_spent"
            updated[key] = updated.get(key, 0) + incurred[key]
        updated["incurred_model_turn_id"] = incurred["turn_id"]
    stop = value.get("stop")
    for kind in BUDGET_COUNTERS:
        key, limit = kind + "_spent", updated[kind + "_limit"]
        amount = value.get(key, 0)
        if type(amount) is not int or amount < 0:
            raise ValueError("invalid budget debit")
        spent = updated.get(key, 0) + amount
        counted = spent - (updated.get("discovery_spent", 0) if kind == "tool" else 0)
        if (amount or not stop) and limit is not None and counted > limit:
            raise ValueError(kind + "_budget_exceeded")
        updated[key] = spent
    since = updated.get("active_since")
    updated["active_spent"] = updated.get("active_spent", 0) + value.get("active_spent", 0) + (max(0, now - since) if since is not None else 0)
    updated["active_since"] = None if stop else now
    if not stop and active_remaining(updated, now) == 0:
        raise ValueError("active_time_budget_exceeded")
    if not stop and (reservation := value.get("token_reservation")):
        tokens = reservation["tokens"]
        if type(tokens) is not int or not 0 < tokens <= value.get("token_spent", 0) or not value.get("model_spent"):
            raise ValueError("invalid token reservation")
        # 每个预算同时只执行一个模型请求。新请求接替时保留上次未核实的预扣。
        updated["token_reservation"] = {"id": reservation["id"], "tokens": tokens}
        updated.pop("model_reservation_block", None)
    if block := value.get("model_reservation_block"):
        updated["model_reservation_block"] = block
    budget.update(updated)
    if stop:
        budget.pop("token_reservation", None)


def settle_token_reservation(budget: dict, reservation_id: str, actual_tokens: int | None) -> int:
    """领取同一次请求的预扣并调整差额；迟到或重复回执不能改动其它预扣。"""
    reservation = budget.get("token_reservation")
    if reservation is None or reservation["id"] != reservation_id:
        return 0
    if actual_tokens is not None and (type(actual_tokens) is not int or actual_tokens <= 0):
        raise ValueError("invalid final token usage")
    delta = 0 if actual_tokens is None else actual_tokens - reservation["tokens"]
    if budget["token_spent"] + delta < 0:
        raise ValueError("invalid token settlement")
    budget["token_spent"] += delta
    del budget["token_reservation"]
    return delta


def final_token_usage(usage) -> int | None:
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    if any(type(value) is not int or value < 0 for value in (prompt, completion, total)):
        return None
    if total <= 0 or total < prompt + completion:
        return None
    # 缓存和推理是已包含在总用量内的明细。
    return total


def exhausted(budget, now):
    return active_remaining(budget, now) == 0 or any(
        budget.get(kind + "_limit") is not None and budget.get(kind + "_spent", 0)
        - (budget.get("discovery_spent", 0) if kind == "tool" else 0) >= budget[kind + "_limit"]
        for kind in BUDGET_COUNTERS)
