"""Strict bounded input values shared by signed task declarations and workflow."""
from __future__ import annotations

import json
import re
from typing import Any

from app.sensitive_data import contains_sensitive_credential


def _object(value: Any, keys: set[str]) -> dict:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("invalid task fields")
    return value


def _text(value: Any, maximum: int = 512, *, field: str = "") -> str:
    # 任务声明可引用用户的路径/链接和多行原话；不是对外工具摘要。
    # source是否来自获准用户仍由proposal核对，文字不产生文件操作授权。
    if type(value) is not str or not value.strip() or len(value) > maximum:
        raise ValueError(f"invalid task text: {field} requires a non-empty string (max {maximum})" if field else "invalid task text")
    if (contains_sensitive_credential(value)
            or any((ord(char) < 32 and char not in "\n\r\t") or ord(char) == 127 for char in value)):
        raise ValueError("unsafe task text")
    return value


def _evidence_id(value: Any) -> None:
    # 宿主签发的标识符只校验格式，归属和有效性由当前任务中的真实回执核对。
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("invalid evidence id")


def _array(value: Any, maximum: int, minimum: int = 0) -> list:
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise ValueError("invalid task array")
    if len({json.dumps(v, sort_keys=True, ensure_ascii=False) for v in value}) != len(value):
        raise ValueError("duplicate task item")
    return value
