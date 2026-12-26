"""Web 与 Telegram 共用的直链批选。磁力及清单指纹只留在短期预览中。"""
from __future__ import annotations

import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any

from app import config
from app.agent.owner_routes import parse_telegram_owner_route
from app.clients.qbittorrent import QBFileSelection
from app.indexers import downloads
from app.logger import get_logger
from app.modules.download_dispatcher import (
    DownloadInput,
    guangya_download_credential_generation,
    request_key,
)
from app.modules.magnet_recognition import enrich_magnets
from app.modules.media_preferences import resolve_download_target
from app.modules.offline import (
    DEFAULT_TARGET_DIR_NAME,
    OfflineFileSelection,
    analyze_offline_url,
)
from app.repositories.download_requests import (
    DownloadRequestRetryFenceError,
    can_replace_magnet_request,
    download_display_title,
    magnet_request_history,
    safe_download_text,
    usable_download_title,
)

logger = get_logger(__name__)
MAX_TEXT = 262144
MAX_LINKS = 50
_MAX_FILES = 4096
_TTL = 900
_MAGNET = re.compile(r"""magnet:\?(?:(?!magnet:\?)[^\s<>"\x60，；、。！？【】（）])+""", re.IGNORECASE)
_WEB_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_TITLE = re.compile(
    r"《[^《》\r\n]+》|^[ \t]*(?:【[^】\r\n]+】|\[[^\]\r\n]+\])(?=[ \t]*(?:"
    r"第[ \t]*[0-9一二三四五六七八九十]+(?:[ \t]*[-–—~～至][ \t]*[0-9一二三四五六七八九十]+)?[ \t]*[集季话話]"
    r"|(?:S\d{1,3}[ ._-]*)?E\d{1,4}\b))", re.IGNORECASE | re.MULTILINE,
)
_ASK = re.compile(
    r"不要(?:下载|提交|添加)|(?:别|先不|暂不|不用)(?:帮我)?(?:下载|提交|添加)|"
    r"什么|为什么|怎样|怎么|哪[些个条部里]|能否|是否|能不能|有什么|[？?]|"
    r"帮我(?:看|查)|查一下|解释|对比|比较|分析|诊断|查进度|查状态|只查|只看|"
    r"有没有|查重|区别|吗(?:$|\s|[，。！])|"
    r"(?:取消|撤销|停止)(?:这[两几二三四五\d]+条|本批|全部)?(?:的)?(?:下载|提交|添加)|"
    r"(?:取消|撤销)(?:这[两几二三四五\d]+条|本批|全部)|"
    r"\b(?:why|what|where|how|explain|compare|do not download|don't download)\b", re.IGNORECASE,
)
# 预览不建立下载请求。每次限量并发解析，写入仍由原下载准入逐项串行处理。
_parsers = threading.BoundedSemaphore(3)
_guard = threading.Lock()


@dataclass
class _Manifest:
    digest: str = ""
    identities: dict[int, tuple[str, int]] = field(default_factory=dict)


@dataclass
class _Batch:
    owner: str
    expires: float
    revision: str
    generation: int | None
    targets: list[dict]
    rows: list[dict]
    sources: dict[str, tuple[DownloadInput, str]]
    manifests: dict[int, _Manifest]
    invalid: int
    duplicates: int


_batches: dict[str, _Batch] = {}


def _lookup(token: str, owner: str) -> _Batch:
    # 调用方持有 _guard。打开、追加、取消、提交都验证同一所有者和有效期。
    batch = _batches.get(token) if isinstance(token, str) else None
    if not batch or batch.owner != owner or batch.expires <= time.monotonic():
        raise ValueError("批量预览已过期、已使用或不属于当前会话，请重新解析")
    return batch


def cancel(token: str, *, owner: str) -> dict:
    with _guard:
        _lookup(token, owner)
        del _batches[token]
    return {"cancelled": True}


def _publish(batch: _Batch, previous: str) -> str:
    with _guard:
        if previous:
            _lookup(previous, batch.owner)
            del _batches[previous]
        now = time.monotonic()
        for key in [k for k, v in _batches.items() if v.expires <= now]:
            del _batches[key]
        if len(_batches) >= 64:
            del _batches[next(iter(_batches))]
        token = secrets.token_urlsafe(18)
        _batches[token] = batch
        return token


def _extract(text: str, previous: _Batch | None) -> tuple[dict[str, tuple[DownloadInput, str]], int, int]:
    sources = previous.sources.copy() if previous else {}
    invalid = previous.invalid if previous else 0
    duplicates = previous.duplicates if previous else 0
    offset = 0
    for match in _MAGNET.finditer(text):
        url = match.group().rstrip(".,;)]}'").replace("&amp;", "&")
        note = _WEB_URL.sub("", text[offset:match.start()])
        offset = match.end()
        try:
            item = downloads.direct_url_input(url)
            identity = request_key(item)
        except ValueError:
            invalid += 1
            continue
        if identity in sources:
            duplicates += 1
            continue
        if len(sources) >= MAX_LINKS:
            raise ValueError(f"每批最多 {MAX_LINKS} 个不同资源，请分批添加")
        sources[identity] = item, safe_download_text(note, fallback="", limit=500)
    if not sources or not offset:
        raise ValueError("没有提取到有效的磁力链接，请检查文本是否完整")
    return sources, invalid, duplicates


def _inspect(pair: tuple[int, tuple[DownloadInput, str]], history: dict, cloud: bool) -> tuple[dict, _Manifest]:
    number, (item, hint) = pair
    manifest = _Manifest()
    previous = history.get(request_key(item))
    title = item.title
    disabled, reason = False, ""
    if previous:
        if not usable_download_title(title):
            title = download_display_title(previous)
        status = previous["status"]
        disabled = not can_replace_magnet_request(previous)
        reason = {
            "completed": "已下载", "manual_review": "受理结果待核对", "failed": "上次下载失败",
            "cancelled": "上次已取消",
        }.get(status, "已有下载请求")
        if disabled and status in {"failed", "cancelled"}:
            reason = "部分目标已受理或待核对"
    decision = analyze_offline_url(item.source_value, item.title)
    row: dict[str, Any] = {
        "id": number, "title": safe_download_text(title, fallback="磁力任务"), "hint": hint,
        "disabled": disabled, "reason": reason, "request_id": previous["id"] if previous else None,
        "files": [], "size": 0, "resolve_error": "", "directory": decision.target_dir_name or DEFAULT_TARGET_DIR_NAME,
    }
    if disabled:
        return row, manifest
    if not cloud or not decision.allowed:
        row["resolve_error"] = decision.reason if cloud else "光鸭未登录，无法读取文件清单"
        return row, manifest
    try:
        with _parsers:
            result = downloads.inspect_offline_download(item, file_identities=manifest.identities)
    except (ValueError, OSError, RuntimeError) as exc:
        logger.info("批量磁力清单未取得 position=%s type=%s", number, type(exc).__name__)
        row["resolve_error"] = "暂时无法读取光鸭文件清单，请稍后重新解析"
        return row, manifest
    files = result["files"]
    if len(files) > _MAX_FILES:
        raise ValueError("单条文件清单过大，请单独处理此资源")
    row.update(files=files, size=sum(f["size"] for f in files))
    if not any(f["selected"] for f in files):
        row["reason"] = "没有符合过滤规则的文件，请核对清单"
    manifest.digest = result["manifest_digest"]
    return row, manifest


def _revision() -> str:
    return config.capture_runtime_config_snapshot().effective_digest


def preview(text: str, *, owner: str, automatic: bool = False, append_to: str = "") -> dict:
    """先识别意图，只有导入预览才读取清单。咨询交还普通会话。"""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT or not owner:
        raise ValueError(f"请提供不超过 {MAX_TEXT} 字符的磁力文本")
    if type(automatic) is not bool or not isinstance(append_to, str):
        raise ValueError("无效的批量导入参数")
    instruction = _TITLE.sub("", _WEB_URL.sub("", _MAGNET.sub("", text)))
    if automatic and (not _MAGNET.search(text) or _ASK.search(instruction)):
        return {"chat": True}
    with _guard:
        previous = _lookup(append_to, owner) if append_to else None
    sources, invalid, duplicates = _extract(text, previous)
    revision = _revision()
    backends = downloads.download_target_readiness("both")
    generation = guangya_download_credential_generation() if backends.get("guangya") else None
    targets = downloads.download_target_options(next(iter(sources.values()))[0], backends)
    history = magnet_request_history(sources)
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="magnet-preview") as pool:
        parsed = pool.map(lambda pair: _inspect(pair, history, generation is not None), enumerate(sources.values(), 1))
        rows, manifests = [], {}
        count = 0
        for row, manifest in parsed:
            count += len(row["files"])
            if count > _MAX_FILES:
                raise ValueError(f"本批清单超过 {_MAX_FILES} 个文件，请分批添加")
            rows.append(row)
            manifests[row["id"]] = manifest
    principal = owner.partition("|")[0]
    if len({row["directory"] for row in rows}) > 1:
        for option in targets:
            if "gy_target_dir" in option:
                option["label"] = downloads.download_target_labels("按规则分流")[option["target"]]
                option.pop("gy_target_dir")
    enrich_magnets(rows, owner=principal, file_identities={
        number: manifest.identities for number, manifest in manifests.items()
    })
    for row in rows:
        row.pop("hint", None)
        row["selected"] = bool(
            not row["disabled"] and not row["in_library"] and row["recommended"]
            and any(f["selected"] for f in row["files"])
        )
    target = resolve_download_target(principal)[0]
    if re.search(r"(?:下载到|推送到|发到|使用|用)\s*(?:qB|qbittorrent)", instruction, re.IGNORECASE):
        target = "qb"
    elif re.search(r"(?:下载到|推送到|发到|使用|用)\s*(?:光鸭|云盘)", instruction):
        target = "guangya"
    else:
        ready = [opt["target"] for opt in targets if opt["ready"] and "nsfw_source_id" not in opt]
        if target not in ready and ready:
            target = ready[0]
    batch = _Batch(owner, time.monotonic() + _TTL, revision, generation, targets, rows, sources,
                   manifests, invalid, duplicates)
    return {
        "token": _publish(batch, append_to), "target": target, "targets": deepcopy(targets), "items": deepcopy(rows),
        "total": len(rows), "duplicates": duplicates, "invalid": invalid,
    }


def _selection(item: DownloadInput, row: dict, choice: dict, target: str, manifest: _Manifest) -> DownloadInput:
    if row["disabled"]:
        raise ValueError("包含已受理的资源，请取消勾选后再确认")
    if not usable_download_title(item.title):
        title = " ".join(filter(None, (row["display_title"], row["episode_label"])))
        item = replace(item, display_title=safe_download_text(title, fallback=""))
    if not row["files"]:
        if target == "qb" and choice.keys() == {"id", "whole"} and choice["whole"] is True:
            return item
        raise ValueError("尚未获得文件清单，仅可明确选择 qBittorrent 整包下载")
    if choice.keys() != {"id", "file_indexes"}:
        raise ValueError("请在本次解析的文件清单中选择需要下载的文件")
    indexes = choice["file_indexes"]
    selection = OfflineFileSelection.from_args(indexes, manifest.digest)
    if selection is None or len(selection.file_indexes) != len(indexes):
        raise ValueError("请检查文件选择是否为空或重复")
    selection.files(row["files"], manifest.digest)
    qb = None
    if target in {"qb", "both"}:
        qb = QBFileSelection(tuple(manifest.identities[index] for index in selection.file_indexes))
    return replace(item, offline_selection=selection if target != "qb" else None, qb_selection=qb)


def _check_revision(batch: _Batch) -> None:
    if _revision() != batch.revision:
        raise ValueError("下载配置已变化，请重新解析")


def _dispatch(batch: _Batch, number: int, item: DownloadInput, option: dict) -> dict:
    target = option["target"]
    source_id = option.get("nsfw_source_id")
    receipt = {"id": number, "request_id": None, "retryable": False}
    try:
        _check_revision(batch)
        _, snapshot = downloads.preview_direct_download(item, target, nsfw_source_id=source_id)
        if target != "qb" and snapshot["guangya_credential_generation"] != batch.generation:
            raise ValueError("光鸭登录已变化，请重新解析")
    except (ValueError, OSError, RuntimeError) as exc:
        logger.info("批量下载预检失败 position=%s type=%s", number, type(exc).__name__)
        return dict(receipt, status="failed", message="配置或登录状态已变化，请重新解析", retryable=True)

    owner, separator, topic = batch.owner.partition("|thread=")
    route = parse_telegram_owner_route(owner)
    thread_id = None
    if route:
        if separator and (not re.fullmatch(r"[1-9][0-9]{0,15}", topic)):
            return dict(receipt, status="failed", message="原 Telegram 话题无法核对，请重新预览")
        thread_id = int(topic) if separator else 0
    try:
        result = downloads.submit_direct_download(
            item, target, origin="telegram" if route else "web", expected_snapshot=snapshot,
            chat_id=route.chat_id if route else "", user_id=route.user_id if route else "",
            telegram_thread_id=thread_id,
            expected_previous_id=batch.rows[number - 1]["request_id"] or 0,
            nsfw_source_id=source_id, expected_gy_target_dir=option.get("gy_target_dir"),
        )
    except (downloads.DirectDownloadPreconditionError, downloads.DownloadSnapshotChanged,
            DownloadRequestRetryFenceError):
        return dict(receipt, status="failed", message="下载条件已变化，请重新解析", retryable=True)
    except Exception as exc:  # noqa: BLE001 - 业务调用可能已写入，缺失回执不能误报可重试失败。
        logger.warning("批量下载提交回执缺失 position=%s type=%s", number, type(exc).__name__)
        return dict(receipt, status="manual_review", message="未取得完整回执，请先核对下载中心")
    status = result["status"]
    labels = {"guangya": "光鸭", "qb": "qBittorrent"}
    accepted = "、".join(labels[key] for key in result["succeeded"])
    if status == "duplicate":
        message = "已有下载请求，已跳过"
    elif status == "submitted":
        message = f"已提交到{accepted}"
    else:
        message = (f"{accepted}已受理。" if accepted else "") + (result["error"] or "请在下载中心核对")
    return dict(receipt, request_id=result["request_id"], status=status, message=message, retryable=status == "failed")


def submit(token: str, *, owner: str, target: str, items: list[dict], nsfw_source_id: str | None = None) -> dict:
    """只接受预览中的选择。整批先校验，再一次领取，逐条返回真实准入结果。"""
    with _guard:
        batch = _lookup(token, owner)
    option = next((o for o in batch.targets if o["target"] == target
                   and o.get("nsfw_source_id") == nsfw_source_id and o["ready"]), None)
    if not option:
        raise ValueError("请选择本次预览中可用的下载目标")
    if not isinstance(items, list) or not 0 < len(items) <= len(batch.rows):
        raise ValueError("请至少选择一条有效的磁力链接")
    sources = list(batch.sources.values())
    selected: dict[int, DownloadInput] = {}
    for choice in items:
        number = choice.get("id") if isinstance(choice, dict) else None
        if type(number) is not int or not 1 <= number <= len(sources) or number in selected:
            raise ValueError("选择的资源编号不存在或重复")
        selected[number] = _selection(
            sources[number - 1][0], batch.rows[number - 1], choice, target, batch.manifests[number],
        )
    _check_revision(batch)
    if target != "qb" and guangya_download_credential_generation() != batch.generation:
        raise ValueError("光鸭登录已变化，请重新解析")
    with _guard:
        _lookup(token, owner)
        del _batches[token]
    results = [_dispatch(batch, number, item, option) for number, item in selected.items()]
    submitted = sum(item["status"] == "submitted" for item in results)
    skipped = sum(item["status"] == "duplicate" for item in results)
    return {"total": len(results), "submitted": submitted, "skipped": skipped,
            "failed": len(results) - submitted - skipped, "items": results}
