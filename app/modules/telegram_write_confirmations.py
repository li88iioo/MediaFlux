"""Telegram 写操作对统一 Agent 一次性确认票据的传输适配。"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from typing import Any, Literal

from app.agent.action_plan_id import normalize_action_plan_id
from app.agent.confirmation import ConfirmationStore, SQLiteConfirmationStore
from app.agent.errors import AgentToolError

_TELEGRAM_WRITE_TOOL = "telegram.write_action"
_CALLBACK_ID_RE = re.compile(
    r"(?P<ticket>[A-Za-z0-9_-]{16,56})\.(?P<index>[0-9]{1,4})"
    r"(?:\.(?P<request>[1-9][0-9]{0,18}))?\Z"
)
_ConfirmationScope = Literal["", "organize_login_check"]


class TelegramWriteConfirmationError(ValueError):
    """确认票据无效、过期或 owner 不匹配。"""


def _telegram_owner(
    chat_id: str | int, user_id: str | int, message_thread_id: Any = None,
    *, scope: _ConfirmationScope = "",
) -> str:
    # 延迟导入避免 Telegram handler/adapter 初始化时形成模块环。
    from app.bot.agent_adapter import telegram_agent_owner

    try:
        owner = telegram_agent_owner(chat_id, user_id)
    except ValueError as exc:
        raise TelegramWriteConfirmationError("当前 Telegram 会话身份无效") from exc
    if message_thread_id is not None:
        try:
            thread_id = int(message_thread_id)
        except (TypeError, ValueError) as exc:
            raise TelegramWriteConfirmationError("当前 Telegram 话题无效") from exc
        if thread_id <= 0:
            raise TelegramWriteConfirmationError("当前 Telegram 话题无效")
        owner = f"{owner}\x1fthread:{thread_id}"
    return f"{owner}\x1fscope:{scope}" if scope else owner


def _bounded_ticket_factory(factory: Callable[[], str]) -> Callable[[], str]:
    """限制 callback ticket 长度，保证 ``tgc:`` 数据不超过 Telegram 64 字节。"""

    def next_token() -> str:
        token = normalize_action_plan_id(factory())
        return token if 16 <= len(token) <= 56 else ""

    return next_token


class TelegramWriteConfirmationStore:
    """把 Telegram 按钮组映射到统一 ConfirmationStore。

    一个按钮组只签发一张 canonical ticket，按钮携带该 ticket 的选择索引。
    普通组沿用 Telegram 用户和话题范围。下载请求组按同一请求替换跨话题旧卡，
    并在领取前核对新卡的物理话题。任一按钮领取后其整组失效。
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = 300,
        max_actions: int = 1024,
        clock: Callable[[], float] | None = None,
        token_factory: Callable[[], str] | None = None,
        _backend: ConfirmationStore | None = None,
    ) -> None:
        if ttl_seconds <= 0 or max_actions <= 1:
            raise ValueError("confirmation store limits must be positive")
        self.ttl_seconds = ttl_seconds
        self.max_actions = max_actions
        source = token_factory or (lambda: secrets.token_urlsafe(18))
        self._store = _backend or ConfirmationStore(
            ttl_seconds=self.ttl_seconds,
            max_entries=self.max_actions,
            clock=clock or time.monotonic,
            token_factory=_bounded_ticket_factory(source),
        )

    @staticmethod
    def _normalize_actions(
        operation: str,
        actions: list[tuple[str, dict[str, Any]]],
        *,
        max_actions: int,
    ) -> tuple[str, list[dict[str, Any]]]:
        operation_name = (operation or "").strip()
        if not operation_name or len(operation_name) > 80:
            raise ValueError("confirmation operation is invalid")
        if not actions:
            raise ValueError("confirmation group must contain at least one action")
        if len(actions) > max_actions:
            raise ValueError("confirmation group exceeds store capacity")

        normalized: list[dict[str, Any]] = []
        for decision, value in actions:
            decision_name = (decision or "").strip()
            if (
                not decision_name
                or len(decision_name) > 40
                or not isinstance(value, dict)
            ):
                raise ValueError("confirmation action is invalid")
            snapshot = {"decision": decision_name, "value": dict(value)}
            try:
                encoded = json.dumps(
                    snapshot,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                    allow_nan=False,
                )
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise ValueError("confirmation action is invalid") from exc
            if len(encoded.encode("utf-8")) > 16 * 1024:
                raise ValueError("confirmation action is too large")
            normalized.append(snapshot)
        return operation_name, normalized

    def create_group(
        self,
        *,
        chat_id: str | int,
        user_id: str | int,
        operation: str,
        actions: list[tuple[str, dict[str, Any]]],
        message_thread_id: Any = None,
        scope: _ConfirmationScope = "",
    ) -> tuple[str, ...]:
        operation_name, normalized = self._normalize_actions(
            operation,
            actions,
            max_actions=self.max_actions,
        )
        owner = _telegram_owner(chat_id, user_id, message_thread_id, scope=scope)
        arguments: dict[str, Any] = {"operation": operation_name, "actions": normalized}
        request_suffix = ""
        if operation_name == "download_request" and normalized[0]["value"].get("request_id") is not None:
            request = str(normalized[0]["value"].get("request_id") or "")
            if not re.fullmatch(r"[1-9][0-9]{0,18}", request) or any(
                str(item["value"].get("request_id")) != request for item in normalized
            ):
                raise ValueError("下载确认组必须绑定同一请求")
            arguments["thread_id"] = int(message_thread_id) if message_thread_id is not None else None
            owner = f"{_telegram_owner(chat_id, user_id, scope=scope)}\x1fdownload:{request}"
            request_suffix = "." + request
        ticket = self._store.issue(
            owner=owner,
            tool_name=_TELEGRAM_WRITE_TOOL,
            arguments=arguments,
            replace_active_ticket=True,
        )
        action_ids = tuple(
            f"{ticket.confirmation_id}.{index}{request_suffix}" for index in range(len(normalized))
        )
        if len(action_ids[-1]) > 60:
            self._store.discard(owner=owner, confirmation_id=ticket.confirmation_id)
            raise ValueError("Telegram 确认按钮标识过长")
        return action_ids

    def create_pair(
        self,
        *,
        chat_id: str | int,
        user_id: str | int,
        operation: str,
        value: dict[str, Any],
        message_thread_id: Any = None,
        scope: _ConfirmationScope = "",
    ) -> tuple[str, str]:
        confirm_id, cancel_id = self.create_group(
            chat_id=chat_id,
            user_id=user_id,
            operation=operation,
            actions=[("confirm", value), ("cancel", value)],
            message_thread_id=message_thread_id,
            scope=scope,
        )
        return confirm_id, cancel_id

    def claim(
        self,
        action_id: str,
        *,
        chat_id: str | int,
        user_id: str | int,
        message_thread_id: Any = None,
        scope: _ConfirmationScope = "",
    ) -> dict[str, Any]:
        match = _CALLBACK_ID_RE.fullmatch((action_id or "").strip())
        if match is None:
            raise TelegramWriteConfirmationError("确认已过期或已处理，请重新发起")
        ticket_id = match.group("ticket")
        choice_index = int(match.group("index"))
        thread_owner = _telegram_owner(chat_id, user_id, message_thread_id, scope=scope)
        request = match.group("request")
        owner = (
            f"{_telegram_owner(chat_id, user_id, scope=scope)}\x1fdownload:{request}"
            if request else thread_owner
        )
        owner_match = self._store.ticket_owner_match(
            owner=owner,
            confirmation_id=ticket_id,
        )
        if owner_match is False:
            raise TelegramWriteConfirmationError("该确认不属于当前用户")
        if owner_match is None:
            raise TelegramWriteConfirmationError("确认已过期或已处理，请重新发起")
        evidence = self._store.inspect_ticket(owner=owner, confirmation_id=ticket_id)
        if evidence is None:
            raise TelegramWriteConfirmationError("确认已过期或已处理，请重新发起")
        if request:
            thread_id = int(message_thread_id) if message_thread_id is not None else None
            if evidence.arguments.get("thread_id") != thread_id:
                raise TelegramWriteConfirmationError("该确认不属于当前话题")
        operation = evidence.arguments.get("operation")
        actions = evidence.arguments.get("actions")
        if (
            evidence.tool_name != _TELEGRAM_WRITE_TOOL
            or not isinstance(operation, str)
            or not operation
            or not isinstance(actions, list)
            or choice_index >= len(actions)
        ):
            raise TelegramWriteConfirmationError("确认内容无效，请重新发起")
        selected = actions[choice_index]
        if not isinstance(selected, dict):
            raise TelegramWriteConfirmationError("确认内容无效，请重新发起")
        decision, value = selected.get("decision"), selected.get("value")
        if not isinstance(decision, str) or not decision or not isinstance(value, dict):
            raise TelegramWriteConfirmationError("确认内容无效，请重新发起")

        # 升级前的下载卡只有话题范围。新范围一经签发，旧卡即失效，
        # 即使新卡已经领取，持久世代仍可在同一领取事务内证明换卡。
        legacy_request = str(value.get("request_id") or "") if operation == "download_request" and not request else ""

        def check_reissued(conn: sqlite3.Connection | None) -> None:
            if conn is None or not legacy_request:
                return
            request_owner = f"{_telegram_owner(chat_id, user_id, scope=scope)}\x1fdownload:{legacy_request}"
            if conn.execute(
                "SELECT 1 FROM agent_confirmation_epochs WHERE owner_digest=?",
                (SQLiteConfirmationStore._owner_digest(request_owner),),
            ).fetchone():
                raise AgentToolError("下载请求确认卡已替换", code="confirmation_invalid")

        try:
            self._store.claim_and_rotate_owner(
                owner=owner, confirmation_id=ticket_id,
                before_claim=check_reissued if legacy_request else None,
            )
        except AgentToolError as exc:
            raise TelegramWriteConfirmationError(
                "确认已过期或已处理，请重新发起"
            ) from exc
        return {
            "decision": decision,
            "operation": operation,
            "value": dict(value),
        }


class SQLiteTelegramWriteConfirmationStore(TelegramWriteConfirmationStore):
    """使用统一 SQLiteConfirmationStore 的 Telegram 传输适配。"""

    def __init__(
        self,
        *,
        ttl_seconds: int = 300,
        max_actions: int = 1024,
        clock: Callable[[], float] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        source = token_factory or (lambda: secrets.token_urlsafe(18))
        backend = SQLiteConfirmationStore(
            ttl_seconds=ttl_seconds,
            max_entries=max_actions,
            clock=clock or time.time,
            token_factory=_bounded_ticket_factory(source),
        )
        super().__init__(
            ttl_seconds=ttl_seconds,
            max_actions=max_actions,
            _backend=backend,
        )


_store: TelegramWriteConfirmationStore = SQLiteTelegramWriteConfirmationStore()


def get_telegram_write_confirmation_store() -> TelegramWriteConfirmationStore:
    return _store


def reset_telegram_write_confirmation_store_for_tests() -> None:
    global _store
    _store = TelegramWriteConfirmationStore()
