"""离线 Bot 端口接入真实 Telegram outbox；不替换发布、领取或身份复验。"""
from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from app import config, database as db
from app.modules import telegram_notification_center as notifications
from app.modules import web_secret


@contextmanager
def offline_telegram_delivery(bot, *, chat_id, user_id, secret=None):
    """让入口和 outbox 使用同一离线 Bot，并保留真实签名与白名单校验。"""
    original_get = config.get
    values = {"TG_CHAT_ID": str(chat_id), "TG_AGENT_ALLOWED_USER_IDS": str(user_id),
              "TG_AGENT_ENABLED": "1", "AGENT_LLM_ENABLED": "1"}
    stopped = notifications._dispatch_stop.is_set()
    with ExitStack() as stack:
        stack.enter_context(patch.object(config, "get", side_effect=lambda key, default="":
                                        values[key] if key in values else original_get(key, default)))
        if secret is not None:
            stack.enter_context(patch.object(web_secret, "configured_web_secret", return_value=secret))
        stack.enter_context(patch("app.notifier.get_bot", return_value=bot))
        stack.enter_context(patch.object(notifications, "wake_telegram_notification_dispatcher", return_value=False))
        notifications._dispatch_stop.clear()
        try:
            yield
        finally:
            notifications._dispatch_stop.set() if stopped else notifications._dispatch_stop.clear()


def delivered_foreground_parts(*, owner=None, session_id=None, turn_id=None):
    """既断言真实终态已发送，也检查每段持久身份、分段总数和 Bot 消息回执。"""
    with db.get_conn() as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM telegram_notification_outbox ORDER BY id")]
    parts = []
    for row in rows:
        payload = json.loads(row["event_json"]).get("_agent_continuation_delivery")
        if not payload or not payload.get("delivery_id", "").startswith("foreground:"):
            continue
        if owner is not None and payload["owner"] != owner:
            continue
        if session_id is not None and payload["session_id"] != session_id:
            continue
        if turn_id is not None and payload["delivery_id"] != "foreground:" + turn_id:
            continue
        parts.append((row, payload))
    assert parts, "终态必须通过真实 outbox 登记，而非只结束进度或直接渲染"
    groups = {}
    for row, payload in parts:
        assert row["status"] == "sent", (row["status"], row.get("last_error"))
        assert row["message_id"] > 0
        assert payload["lifecycle_id"]
        groups.setdefault(payload["delivery_id"], []).append(payload)
    for group in groups.values():
        assert all(part["reply_parts_total"] == len(group) for part in group)
        assert len({part["reply_digest"] for part in group}) == 1
    return parts
