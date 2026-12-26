"""资源站结果解析、持久化与下载分发的唯一权威服务。

Web、Telegram、Agent 与订阅统一复用同一套解析、幂等准入、
异常恢复和分发状态机，避免入口间产生行为差异。
"""
from __future__ import annotations

import asyncio
import hashlib
import threading
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, TypedDict
from urllib.parse import urlsplit

from app import config
from app.repositories import download_requests as download_requests_repo
from app.repositories import agent_download_verification as agent_download_verification_repo
from app.clients.guangya import GuangYaClient, close_guangya_client, read_guangya_credential_generation
from app.clients.http import HttpError, HttpInvalidResponse, HttpResponseTooLarge
from app.clients.qbittorrent import QBFileSelection
from app.indexers.config import AIPAN_URL, DYGANG_URL, YS5266_URL, SENSITIVE_INDEXER_SITE_IDS
from app.indexers.errors import IndexerResultExpired, IndexerResultNotFound, IndexerUnavailable, IndexerValidationError
from app.indexers.models import IndexerItem, ResolvedDownload
from app.indexers.providers.base import magnet_infohash
from app.logger import get_logger
from app.modules import episode_audit
from app.modules.media_identity import normalize_episode_verification
from app.modules.offline import OfflineFileSelection, OfflineRules, inspect_offline_resource
from app.modules.qb_control import QB_DOWNLOAD_KEYS, qb_download_runtime, qb_profile_revision
from app.modules.web_secret import signed_context_fingerprint
from app.modules.download_dispatcher import (
    DownloadInput,
    create_request,
    dispatch_missing_targets,
    dispatch_request,
    download_resubmit_capabilities,
    guangya_download_credential_generation,
    normalize_download_url,
    prepare_download_input,
    public_dispatch_summary,
    public_download_error,
    request_key,
    request_keys,
    request_source_alias_key,
    resubmit_download_request,
    parse_torrent_manifest,
    route_download_url,
    torrent_download_input,
)
from app.repositories.download_requests import (
    download_display_title,
    enrich_download_display_title,
    usable_download_title,
)
from app.repositories.download_requests import DOWNLOAD_TARGETS

logger = get_logger(__name__)

INDEXER_RESUBMITTABLE_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "manual_review"}
)
_SPLIT_SITE_HOSTS = {
    host for base in (AIPAN_URL, DYGANG_URL, YS5266_URL)
    for hostname in (urlsplit(base).hostname or "",)
    for host in (hostname, hostname.removeprefix("www."))
}
_DOWNLOAD_LIMIT = 3
# Semaphore 在发生等待后会强持有事件循环；缓存值也必须弱引用，
# 否则弱 key 被自己的 value 反向保活，反复 asyncio.run 会泄漏已关闭循环。
_DOWNLOAD_LIMITERS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.ReferenceType[asyncio.Semaphore]
] = (
    weakref.WeakKeyDictionary()
)
_DOWNLOAD_LIMITERS_LOCK = threading.Lock()


class InvalidDownloadData(ValueError):
    """已解析资源无法转换为安全下载输入。"""


class DownloadRequestCreationError(RuntimeError):
    """下载请求未能持久化。"""


class DirectDownloadPreconditionError(ValueError):
    """直接下载前置校验拒绝，尚未创建请求或调用下载后端。"""


class DirectDownloadTargetChanged(DirectDownloadPreconditionError):
    def __init__(self, message: str = "光鸭接收目录已变化，请核对最新目标后重新确认"):
        super().__init__(message)


class DownloadSnapshotChanged(IndexerValidationError):
    code = "confirmation_stale"
    default_public_message = "资源或下载配置已变化，请重新预检"


def prepare_download_verifications(
    service, result_ids: list[str], targets: list[dict], *, scope: str = "manual",
) -> dict[str, list[dict]]:
    """只读核验选中资源的缺集目标；按作品/季共享审计，不接受客户端缺集结论。"""
    if not isinstance(result_ids, list) or any(not isinstance(item, str) or not item for item in result_ids):
        raise ValueError("result_ids 必须是资源 ID 列表")
    if not isinstance(targets, list):
        raise ValueError("verification targets 必须是列表")
    selected = set(result_ids)
    claims: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError("复核目标必须是对象")
        result_id = target.get("result_id")
        if not isinstance(result_id, str) or result_id not in selected:
            raise ValueError("复核目标必须属于当前选中的资源 ID")
        seen.add(result_id)
        if "target_episode" in target:
            raise ValueError("复核目标使用 episode 指定集号")
        arguments = {key: value for key, value in target.items() if key != "result_id"}
        arguments["target_episode"] = arguments.pop("episode", None)
        arguments = episode_audit.normalize_episode_audit_arguments(arguments)
        if arguments.get("season") is None or arguments.get("target_episode") is None:
            raise ValueError("复核目标必须指定 season 和 episode")
        claims.append((result_id, arguments))
    for result_id in seen:
        service.get_result(result_id, scope=scope)
    return _audit_missing_targets(claims)


def _audit_missing_targets(claims: list[tuple[str, dict]], *, frozen: bool = False) -> dict[str, list[dict]]:
    grouped: dict[tuple, list[tuple[str, dict]]] = {}
    for result_id, target in claims:
        # 数字片名与作品编号是两个不同的检索范围。
        key = (target["tmdb_id"], "" if target["tmdb_id"] else target["query"],
               target["season"], target["as_of"], target.get("library_name", ""))
        grouped.setdefault(key, []).append((result_id, target))
    prepared: dict[str, list[dict]] = {}
    for group in grouped.values():
        arguments = dict(group[0][1])
        if len({item[1]["target_episode"] for item in group}) > 1:
            arguments.pop("target_episode")
        audit = episode_audit.audit_series_episodes(arguments, refresh=True)
        for result_id, target in group:
            verification = episode_audit.missing_episode_verification(
                audit, season=target["season"], episode=target["target_episode"],
            )
            if verification is None:
                raise ValueError("服务端审计未确认指定季集缺失，不能登记自动复核")
            if frozen and any(verification[k] != target[k] for k in ("tmdb_id", "library_name", "as_of")):
                raise ValueError("缺集目标所属作品、日期或媒体库已变化")
            bucket = prepared.setdefault(result_id, [])
            if verification not in bucket:
                bucket.append(verification)
    return prepared


def recheck_download_verifications(targets: dict[str, list[dict]]) -> None:
    """解析全部资源之后，再核对冻结的库与季集。标题变化不影响同一 TMDB 作品。"""
    claims = []
    try:
        for result_id, proofs in targets.items():
            if not proofs:
                raise ValueError("缺少待核对的季集")
            for proof in proofs:
                item = normalize_episode_verification(proof)
                if not item:
                    raise ValueError("无效的缺集目标")
                item["query"] = item.pop("title")
                item["target_episode"] = item.pop("episode")
                claims.append((result_id, item))
        _audit_missing_targets(claims, frozen=True)
    except ValueError as exc:
        raise DownloadSnapshotChanged(public_message="缺集状态已变化或无法核实，请重新核对媒体库后再下载") from exc


def enqueue_download_verification(
    receipt: dict, verification: dict | list[dict] | None, *, owner: str,
) -> dict:
    """为真实单项受理回执登记已冻结目标；登记失败不改写下载受理事实。

    verification 来自服务端预检/确认元数据，不能直接传入客户端自报的证据。
    一次请求可以核验多个季集；相同目标幂等，异 owner 不覆盖。
    """
    request_id = receipt.get("request_id") if isinstance(receipt, dict) else None
    result = {"status": "not_eligible", "request_id": request_id}
    proofs = []
    for item in (verification if isinstance(verification, list) else [verification]):
        proof = normalize_episode_verification(item)
        if proof is None:
            return result
        proofs.append(proof)
    if (type(request_id) is not int or not 0 < request_id <= 2_147_483_647
            or receipt.get("target") not in DOWNLOAD_TARGETS
            or receipt.get("status") not in {"submitted", "partial", "failed"}
            or not set(receipt.get("succeeded") or []) & {"qb", "guangya"}
            or not proofs
            or not isinstance(owner, str) or len(owner) > 512):
        return result
    # 复用现有 owner 路由语法，不将普通 owner 回退到全局 Telegram chat。
    from app.agent.owner_routes import parse_telegram_owner_route

    route = parse_telegram_owner_route(owner)
    try:
        request = download_requests_repo.get_download_request(request_id)
        if request is None or request["targets"] != receipt["target"]:
            return result
        status = agent_download_verification_repo.enqueue_agent_download_verification(
            request_id, targets=proofs, owner=owner, chat_id=route.chat_id if route else "",
        )
        return {**result, "status": status}
    except Exception as exc:
        logger.warning("下载已受理，自动复核登记失败 type=%s", type(exc).__name__)
        return {**result, "status": "error", "error": "自动复核登记失败；下载受理结果不变"}


def _download_limiter() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _DOWNLOAD_LIMITERS_LOCK:
        reference = _DOWNLOAD_LIMITERS.get(loop)
        limiter = reference() if reference is not None else None
        if limiter is None:
            limiter = asyncio.Semaphore(_DOWNLOAD_LIMIT)
            _DOWNLOAD_LIMITERS[loop] = weakref.ref(limiter)
        return limiter


async def _resolve(
    service, result_id: str, *, scope: str = "manual"
) -> tuple[Any, ResolvedDownload]:
    item = service.get_result(result_id, scope=scope)
    resolved = await service.resolve(result_id, scope=scope)
    if not isinstance(resolved, ResolvedDownload):
        raise HttpInvalidResponse("provider returned invalid download")
    return item, resolved


class _DownloadDestination(TypedDict, total=False):
    gy_target_dir: str
    gy_target_name: str
    qb_save_path: str
    qb_category: str


class _DirectDispatchOptions(TypedDict, total=False):
    guangya_credential_generation: int
    qb_runtime_config: dict[str, Any]
    telegram_thread_id: int
    telegram_owner: tuple[str, str]
    offline_selection: OfflineFileSelection
    qb_selection: QBFileSelection


class _RequestOptions(TypedDict, total=False):
    admission_id: int
    verification_targets: list[dict]
    verification_owner: str
    user_id: str


@dataclass(frozen=True)
class DownloadRoute:
    """目标选择与最终派发共享同一份参数。只有 revision 可交给客户端。"""

    qb_runtime: dict[str, Any] | None = field(default=None, repr=False)
    qb_revision: str = ""
    generation: int | None = None
    cloud_revision: str = ""
    cloud_rules: OfflineRules | None = field(default=None, repr=False)
    nsfw_sources: tuple[dict[str, str], ...] = field(default=(), repr=False)

    def revision(self, target: str) -> str:
        if target == "qb":
            return self.qb_revision
        if target == "guangya":
            return self.cloud_revision
        return hashlib.sha256(f"{self.qb_revision}:{self.cloud_revision}".encode()).hexdigest()

    def require_revision(self, target: str, expected_revision: str) -> None:
        if self.revision(target) != expected_revision:
            raise DirectDownloadTargetChanged("下载目标或登录账号已变化，请核对最新目标后重新确认")

    def dispatch_options(self) -> _DirectDispatchOptions:
        options: _DirectDispatchOptions = {}
        if self.qb_runtime is not None:
            options["qb_runtime_config"] = self.qb_runtime
        if self.generation is not None:
            options["guangya_credential_generation"] = self.generation
        return options


def capture_download_route(target: str, *, expected_revision: str | None = None) -> DownloadRoute:
    from app.modules.organize_sources import list_nsfw_download_sources

    if target not in DOWNLOAD_TARGETS:
        raise DirectDownloadPreconditionError("下载目标无效")
    qb_runtime = generation = cloud_rules = None
    sources: tuple[dict[str, str], ...] = ()
    qb_revision = cloud_revision = ""
    if target in {"qb", "both"}:
        values = config.get_many(QB_DOWNLOAD_KEYS)
        qb_runtime = qb_download_runtime(values)
        qb_revision = signed_context_fingerprint(
            [qb_profile_revision(values), values["QB_CATEGORY"]], domain="qb-download",
        )
    if target in {"guangya", "both"}:
        try:
            generation = guangya_download_credential_generation()
        except ValueError:
            # 未登录仍可列出选择和待处理项，写入前由同一客户端检查登录状态与世代。
            generation = read_guangya_credential_generation()
        cloud_rules = OfflineRules.from_config()
        sources = tuple(list_nsfw_download_sources())
        cloud_revision = signed_context_fingerprint(
            [generation, asdict(cloud_rules), sources],
            domain="guangya-download",
        )
    route = DownloadRoute(qb_runtime, qb_revision, generation, cloud_revision, cloud_rules, sources)
    if expected_revision is not None:
        route.require_revision(target, expected_revision)
    return route


def download_target_revision(target: str) -> str:
    return capture_download_route(target).revision(target)


def indexer_download_destination(item: Any, target: str, *, route: DownloadRoute | None = None) -> _DownloadDestination:
    """按服务端保存的来源分类路由；预检与提交共享，不从资源标题猜测。"""
    site_id = item.get("site_id") if isinstance(item, dict) else item.site_id
    if target not in {"guangya", "both"} or site_id not in SENSITIVE_INDEXER_SITE_IDS:
        return {}
    from app.modules.organize_sources import list_nsfw_download_sources

    sources = route.nsfw_sources if route is not None else list_nsfw_download_sources()
    if len(sources) != 1:
        raise IndexerValidationError(
            "sensitive cloud download requires an unambiguous organizing source",
            public_message=(
                "尚未配置启用的 NSFW 整理来源，不能将此资源提交到普通离线目录"
                if not sources else
                "存在多个 NSFW 整理来源，请先明确唯一接收来源，未提交下载"
            ),
        )
    return {"gy_target_dir": sources[0]["id"], "gy_target_name": sources[0]["name"]}


def download_target_labels(guangya_dir_name: str | None = None) -> dict[str, str]:
    """下载目标的展示名；尚未取得下载输入时展示配置的默认目录名。"""
    from app.modules.offline import DEFAULT_TARGET_DIR_NAME

    if guangya_dir_name is None:
        guangya_dir_name = config.get("OFFLINE_TARGET_DIR_NAME", "")
    name = " ".join(guangya_dir_name.split()) or DEFAULT_TARGET_DIR_NAME
    if len(name) > 40:
        name = name[:39].rstrip() + "…"
    cloud = f"光鸭·{name}"
    return {"qb": "qBittorrent", "guangya": cloud, "both": f"{cloud} + qBittorrent"}


def download_target_options(item: DownloadInput, backends: dict[str, bool]) -> list[dict[str, Any]]:
    """TG 选择卡与 Web 下载卡共用的目标顺序和名称；NSFW 选项来自成人专用整理来源。

    带 nsfw_source_id 键的选项提交到对应来源目录；值为空表示尚未配置，仅作提示不可提交。
    """
    route = capture_download_route("both")
    destination = download_target_destination(item, "guangya", rules=route.cloud_rules)
    labels = download_target_labels(destination["gy_target_name"])
    cloud = {"gy_target_dir": destination["gy_target_dir"]}
    options: list[dict[str, Any]] = [{"target": "guangya", "label": labels["guangya"], **cloud}, {"target": "qb", "label": labels["qb"]}]
    sources = route.nsfw_sources
    names = [" ".join((source.get("name") or "未命名来源").split()) for source in sources]
    counts = Counter(names)
    seen: Counter[str] = Counter()
    for source, name in zip(sources, names):
        suffix = ""
        if counts[name] > 1:
            seen[name] += 1
            suffix = f" #{seen[name]}"
        label = name[: max(1, 40 - len(suffix))].rstrip() + suffix
        options.append({"target": "guangya", "nsfw_source_id": source["id"].strip(), "label": f"光鸭·NSFW · {label}"})
    if not sources:
        options.append({"target": "guangya", "nsfw_source_id": "", "label": "光鸭·NSFW"})
    options.append({"target": "both", "label": labels["both"], **cloud})
    for option in options:
        target = option["target"]
        option["ready"] = option.get("nsfw_source_id") != "" and not download_target_readiness_error(target, backends)
        if option["ready"]:
            option["target_revision"] = route.revision(target)
    return options


def nsfw_download_destination(source_id: str) -> _DownloadDestination:
    from app.modules.organize_sources import find_nsfw_download_source

    source_id = source_id.strip()
    source = find_nsfw_download_source(source_id)
    if source is None:
        raise DirectDownloadPreconditionError(
            "NSFW 来源已变更，本次未提交，请重新选择" if source_id else "未配置 NSFW 整理来源，本次未提交")
    return {"gy_target_dir": source["id"], "gy_target_name": source["name"]}


def download_target_destination(
    item: DownloadInput,
    target: str,
    *,
    nsfw_source_id: str | None = None,
    expected_gy_target_dir: str | None = None,
    rules: OfflineRules | None = None,
) -> _DownloadDestination:
    """同一离线决策用于 Web/TG 展示、复验和确认后的目录提交。"""
    from app.modules.offline import DEFAULT_TARGET_DIR_NAME, analyze_offline_url

    if target not in DOWNLOAD_TARGETS:
        raise DirectDownloadPreconditionError("下载目标无效")
    if nsfw_source_id is not None:
        if target != "guangya":
            raise DirectDownloadPreconditionError("NSFW 下载目标无效")
        return nsfw_download_destination(nsfw_source_id)
    if target == "qb":
        return {}
    decision = analyze_offline_url(
        item.source_value, item.title, rules,
        content_type="application/x-bittorrent" if item.torrent_data is not None else item.content_type,
    )
    if item.offline_selection is not None and not decision.allowed:
        raise DirectDownloadPreconditionError(decision.reason)
    if expected_gy_target_dir is not None and expected_gy_target_dir != decision.target_dir_id:
        raise DirectDownloadTargetChanged()
    return {
        "gy_target_dir": decision.target_dir_id,
        "gy_target_name": decision.target_dir_name.strip() or DEFAULT_TARGET_DIR_NAME,
    }


def download_target_readiness(target: str) -> dict[str, bool]:
    readiness = {}
    if target in {"qb", "both"}:
        readiness["qb"] = bool((config.get("QB_URL", "") or "").strip())
    if target in {"guangya", "both"}:
        client = None
        try:
            client = GuangYaClient()
            readiness["guangya"] = client.logged_in
        except Exception:
            readiness["guangya"] = False
        finally:
            close_guangya_client(client)
    return readiness


def download_target_readiness_error(target: str, backends: dict[str, bool]) -> str:
    labels = {"qb": "qBittorrent", "guangya": "光鸭"}
    unavailable = [label for backend, label in labels.items() if target in (backend, "both") and not backends.get(backend)]
    return "、".join(unavailable) + " 尚未配置或登录" if unavailable else ""


def require_download_target_ready(target: str) -> dict[str, bool]:
    if target not in DOWNLOAD_TARGETS:
        raise DirectDownloadPreconditionError("下载目标无效")
    readiness = download_target_readiness(target)
    error = download_target_readiness_error(target, readiness)
    if error:
        raise DirectDownloadPreconditionError(error)
    return readiness


def preflight_indexer_download(service, result_id: str, target: str, *, scope: str = "manual",
                               route: DownloadRoute | None = None) -> dict:
    """采集唯一下载事实；不解析远端资源、不提交，也不包含凭据。"""
    if target not in DOWNLOAD_TARGETS:
        raise IndexerValidationError(public_message="下载目标无效")
    item = service.get_result(result_id, scope=scope)
    if item.site_id == "btbtla":
        try:
            detail_host = (urlsplit(item.detail_url or "").hostname or "").lower().rstrip(".")
        except ValueError:
            detail_host = ""
        if detail_host in _SPLIT_SITE_HOSTS:
            raise IndexerResultExpired(public_message="资源站点已拆分，旧资源确认已过期，请重新搜索后确认。")
    if item.download_state not in {"ready", "resolvable"} or not item.download_kinds:
        raise IndexerValidationError(public_message="该资源当前不可下载")
    route = route or capture_download_route(target)
    destination = indexer_download_destination(item, target, route=route)
    if route.qb_runtime is not None:
        destination.update(qb_save_path="", qb_category=route.qb_runtime["category"])
    routing = {}
    if route.cloud_rules is not None and not destination.get("gy_target_dir"):
        rules = route.cloud_rules
        routing = {name: getattr(rules, name) for name in (
            "target_dir_id", "target_dir_name", "secondary_enabled", "secondary_dir_id", "secondary_dir_name",
        )}
        routing["secondary_keywords"] = list(rules.secondary_keywords)
    backends = download_target_readiness(target)
    credentials = ({"guangya_credential_generation": route.generation} if backends.get("guangya") else {})
    size = item.to_public_dict()["size_text"] if isinstance(item, IndexerItem) else getattr(item, "size_text", None)
    return {
        "result_id": result_id, "target": target,
        "target_revision": route.revision(target),
        **({"size_text": _download_text(size, 40)} if isinstance(size, str) and size else {}),
        "site_id": str(item.site_id), "site_name": str(item.site_name), "title": str(item.title),
        "download_state": str(item.download_state), "download_kinds": sorted(item.download_kinds),
        "backends": backends, "destination": destination, "routing": routing, **credentials,
    }


def preflight_indexer_download_batch(service, result_ids: list[str], target: str, *, scope: str = "manual") -> dict:
    """按输入顺序冻结整批事实；确认前不解析远端资源、不创建下载请求。"""
    if not result_ids:
        raise IndexerValidationError(public_message="请选择至少一个资源")
    return {"target": target, "resources": [
        preflight_indexer_download(service, result_id, target, scope=scope) for result_id in result_ids
    ]}


def _download_text(value: Any, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]


def _receiving_folders(snapshot: dict) -> list[str]:
    """仅展示已采集的业务目录，不再次读取配置或另算指纹。"""
    destination, routing = snapshot["destination"], snapshot["routing"]
    folders = []
    if snapshot["target"] in {"qb", "both"}:
        name = destination["qb_save_path"].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        folders.append("qBittorrent：" + (_download_text(name, 100) or "使用下载器默认保存目录"))
    if snapshot["target"] in {"guangya", "both"}:
        name = destination.get("gy_target_name") or routing.get("target_dir_name")
        text = "光鸭：" + (_download_text(name, 100) or "默认接收目录") + " / 每任务隔离目录"
        if routing.get("secondary_enabled") and routing.get("secondary_dir_id") not in {"", "0"}:
            text += "；匹配二次分流规则时改用「" + (_download_text(routing["secondary_dir_name"], 100) or "二次分流目录") + "」"
        folders.append(text)
    return folders


def preview_indexer_download_batch(service, result_ids: list[str], target: str, *, scope: str = "manual") -> tuple[dict, dict]:
    """公开预览与冻结事实共用一次采集；不解析资源、不创建下载请求。"""
    try:
        snapshot = preflight_indexer_download_batch(service, result_ids, target, scope=scope)
        snapshots = snapshot["resources"]
    except HttpError as exc:
        return {"ok": False, "status": exc.code, "summary": exc.public_message, "data": {}, "error": exc.public_message}, {}
    readiness = snapshots[0]["backends"]
    unavailable = [name for name, ready in readiness.items() if not ready]
    if unavailable:
        labels = {"qb": "qBittorrent", "guangya": "光鸭"}
        return {"ok": False, "status": "not_configured", "summary": f"{'、'.join(labels[name] for name in unavailable)} 尚未配置或登录",
                "data": {"target": target, "backends": readiness}, "error": "所选下载目标尚未就绪。"}, {}
    resources = [{
        "result_id": item["result_id"], "site_id": _download_text(item["site_id"], 32),
        "site_name": _download_text(item["site_name"], 80), "title": _download_text(item["title"], 300),
        "download_state": item["download_state"],
        **({"size_text": item["size_text"]} if item.get("size_text") else {}),
        "download_kinds": [kind for kind in item["download_kinds"] if kind in {"magnet", "torrent"}],
        "receiving_folder": _download_text(item["destination"].get("gy_target_name", ""), 100),
    } for item in snapshots]
    data = {
        "count": len(resources), "resources": resources,
        "target": target, "backends": readiness,
        "receiving_folders": list(dict.fromkeys(folder for item in snapshots for folder in _receiving_folders(item))),
        "effects": ["服务端解析短期资源结果", "每项独立创建幂等下载请求", "向所选下载后端提交任务；部分失败不回滚已成功项"],
    }
    return {"ok": True, "status": "confirmation_required", "summary": f"确认后将提交 {len(resources)} 个资源到所选下载目标",
            "data": data, "error": ""}, snapshot


def _torrent_filename(resolved: ResolvedDownload) -> str:
    filename = (resolved.filename or "").strip()
    if filename:
        return PurePosixPath(filename).name or "resource.torrent"
    if isinstance(resolved.value, bytes):
        return "resource.torrent"
    parsed = urlsplit(resolved.value or "")
    return PurePosixPath(parsed.path).name or "resource.torrent"


async def _resolved_download_input(service, stored, resolved: ResolvedDownload):
    try:
        if resolved.kind == "magnet":
            return replace(normalize_download_url(str(resolved.value or "")), display_title=str(stored.title or ""))
        client = service.registry.get(stored.site_id).http_client_for_result(stored)
        if isinstance(resolved.value, bytes):
            max_bytes = int(getattr(client, "max_response_bytes", 2 * 1024 * 1024))
            if len(resolved.value) > max_bytes:
                raise HttpResponseTooLarge(
                    "provider returned oversized torrent bytes"
                )
            return torrent_download_input(_torrent_filename(resolved), resolved.value)

        response = await client.get(resolved.value or "")
        if response.status_code != 200:
            raise IndexerUnavailable("torrent upstream failed")
        content_type = str(response.headers.get("content-type") or "").split(
            ";", 1
        )[0].lower()
        if content_type not in {
            "application/x-bittorrent",
            "application/octet-stream",
        }:
            raise HttpInvalidResponse("torrent content type invalid")
        return torrent_download_input(_torrent_filename(resolved), response.body)
    except ValueError as exc:
        raise InvalidDownloadData() from exc


def _failed_download_result(result_id: str, target: str, error: str) -> dict[str, Any]:
    return {
        "result_id": result_id,
        "ok": False,
        "request_id": 0,
        "created": False,
        "target": target,
        "status": "failed",
        "succeeded": [],
        "failed": [],
        "duplicate": False,
        "error": error,
    }


def _target_name(targets: tuple[str, ...]) -> str:
    return "both" if set(targets) == {"qb", "guangya"} else targets[0]


def _recorded_unknown_targets(stages: Iterable[Mapping[str, str]]) -> list[str]:
    return [stage["key"] for stage in stages
            if stage["key"] in ("qb", "guangya") and stage["status"] == "outcome_unknown"]


def _duplicate_dispatch_result(existing, target: str) -> dict[str, Any]:
    request_id = int(existing["id"] or 0)
    existing_status = str(existing["status"] or "").strip().lower()
    backend_field = {"qb": "qb_status", "guangya": "gy_status"}.get(target)
    target_status = str(existing[backend_field] or existing_status) if backend_field else existing_status
    review_stages = download_requests_repo.download_request_review_stages(existing, target=target)
    review_required = bool(review_stages)
    can_resubmit = False
    if existing_status in INDEXER_RESUBMITTABLE_STATUSES:
        try:
            capability = download_resubmit_capabilities(
                existing,
                allow_completed=True,
            ).get(target) or {}
            can_resubmit = bool(capability.get("enabled"))
        except (IndexError, KeyError, TypeError, ValueError):
            # 兼容迁移期残缺记录；重复保护本身不能因展示能力判断而失效。
            can_resubmit = False
    return {
        "handled": False,
        "ok": False,
        "request_id": request_id,
        "status": "duplicate",
        "succeeded": [],
        "failed": [],
        "duplicate": True,
        "error": public_download_error(duplicate=True, existing_status=target_status,
                                       review_required=review_required, can_resubmit=can_resubmit),
        "existing_status": existing_status,
        "existing_target_status": target_status,
        "review_required": review_required,
        "unknown_targets": _recorded_unknown_targets(review_stages),
        "can_resubmit": can_resubmit,
        "resubmit_target": target if can_resubmit else "",
    }


def resubmit_indexer_download_request(
    request_id: int,
    target: str,
) -> dict[str, Any]:
    """按用户明确操作为资源站历史任务创建 successor 请求。"""
    normalized_target = (target or "").strip().lower()
    if normalized_target not in DOWNLOAD_TARGETS:
        return {"ok": False, "error": "下载目标无效"}
    existing = download_requests_repo.get_download_request(request_id)
    if existing is None:
        return {"ok": False, "not_found": True, "error": "下载请求不存在"}
    existing_status = str(existing["status"] or "").strip().lower()
    if existing_status not in INDEXER_RESUBMITTABLE_STATUSES:
        return _duplicate_dispatch_result(existing, normalized_target)
    capability = download_resubmit_capabilities(
        existing,
        allow_completed=True,
    ).get(normalized_target) or {}
    if not capability.get("enabled"):
        return {
            "ok": False,
            "blocked": True,
            "error": str(capability.get("reason") or "当前目标不可重新提交"),
        }
    return resubmit_download_request(
        request_id,
        normalized_target,
        allow_completed=True,
        origin=str(existing["origin"] or "indexer"),
    )


def _existing_download_request(item: DownloadInput, keys: tuple[str, ...]):
    """分组与提交共享仓库的内容身份/HTTP来源别名匹配规则。"""
    existing = download_requests_repo.get_download_request_by_request_key(keys[0])
    if existing is None and len(keys) > 1:
        existing = download_requests_repo.get_download_request_by_request_keys(
            keys, source_alias_key=request_source_alias_key(item),
        )
    return existing


def _persist_and_dispatch(
    item,
    origin: str,
    target: str,
    *,
    chat_id: str = "",
    user_id: str = "",
    message_id: str = "",
    admission_id: int | None = None,
    gy_target_dir: str = "",
    gy_target_name: str = "",
    qb_save_path: str | None = None,
    qb_category: str | None = None,
    qb_runtime_config: dict[str, Any] | None = None,
    qb_task_id_hint: str = "",
    rss_item_id: int | None = None,
    rss_entry_id: int | None = None,
    automatic_rss: bool = False,
    log_path: str | None = None,
    verification_targets: list[dict] | None = None,
    verification_owner: str = "",
    check_cancelled: Callable[[], None] | None = None,
    guangya_credential_generation: int | None = None,
    telegram_thread_id: int | None = None,
) -> tuple[dict[str, Any], int, dict[str, Any]]:
    dispatch_kwargs: dict[str, Any] = {}
    if telegram_thread_id is not None:
        dispatch_kwargs["telegram_thread_id"] = telegram_thread_id
        dispatch_kwargs["telegram_owner"] = (chat_id, user_id)
    if guangya_credential_generation is not None:
        dispatch_kwargs["guangya_credential_generation"] = guangya_credential_generation
    if check_cancelled is not None:
        check_cancelled()
        dispatch_kwargs["check_cancelled"] = check_cancelled
    if gy_target_dir:
        dispatch_kwargs["gy_target_dir"] = gy_target_dir
    if gy_target_name:
        dispatch_kwargs["gy_target_name"] = gy_target_name
    if qb_save_path is not None:
        dispatch_kwargs["qb_save_path"] = qb_save_path
    if qb_category is not None:
        dispatch_kwargs["qb_category"] = qb_category
    if qb_runtime_config is not None:
        dispatch_kwargs["qb_runtime_config"] = qb_runtime_config
    if qb_task_id_hint:
        dispatch_kwargs["qb_task_id_hint"] = qb_task_id_hint
    if rss_item_id is not None:
        dispatch_kwargs["rss_item_id"] = rss_item_id
    if log_path is not None:
        dispatch_kwargs["log_path"] = log_path

    item = prepare_download_input(item, target)
    if check_cancelled is not None:
        check_cancelled()
    keys = request_keys(item)
    if rss_entry_id is not None:
        from app.repositories.rss import bind_rss_entry_download
        bind_rss_entry_download(rss_entry_id, keys[0], target, automatic=automatic_rss)
    existing = _existing_download_request(item, keys)
    if (existing is not None and existing["status"] == "pending"
            and item.kind == existing["kind"] == "http" and item.torrent_data
            and item.source_value == existing["source_value"]):
        from app.repositories.download_requests import bind_verified_torrent_identity

        # 复用历史HTTP请求时也要保留本次已验证的bytes，不能丢失动态URL的MIME语义。
        owner = bind_verified_torrent_identity(
            int(existing["id"]), item.source_value, item.torrent_data, keys, pending_only=True,
            source_alias_key=request_source_alias_key(item),
        )
        existing = download_requests_repo.get_download_request(owner)
    dispatch_target = target
    created: dict[str, Any] | None = None
    append_to = None
    request_id = 0
    if existing is not None:
        existing_id = int(existing["id"] or 0)
        existing_status = str(existing["status"] or "")
        terminal = existing_status in {"completed", "failed", "cancelled"}
        unsubmitted = download_requests_repo.unsubmitted_download_targets(existing, target)
        if verification_targets and not (terminal and unsubmitted):
            # pending 恢复、补后端以及纯去重都绑定原请求；绑定先于任何远端提交。
            # 同源请求可能属于其他会话，仓库负责保留原 owner，不能改通知归属。
            registration = agent_download_verification_repo.enqueue_agent_download_verification(
                existing_id, targets=verification_targets, owner=verification_owner, chat_id=chat_id,
            )
            if registration not in {"queued", "existing"} and (existing_status == "pending" or unsubmitted):
                raise IndexerValidationError(public_message="复核目标未能登记，未提交下载")
        if (usable_download_title(item.display_title)
                and not usable_download_title(download_display_title(existing))):
            enrich_download_display_title(existing_id, item.display_title)
        if terminal and unsubmitted:
            dispatch_target = _target_name(unsubmitted)
        else:
            if admission_id is not None:
                download_requests_repo.bind_media_download_admission_request(admission_id, existing_id)
            created = {"id": existing_id, "created": False}
            request_id = existing_id
            # pending 走原请求首次认领；补投只接管尚未受理的目标。
            if existing_status != "pending":
                if not unsubmitted:
                    return created, request_id, _duplicate_dispatch_result(existing, target)
                append_to = existing
                dispatch_target = _target_name(unsubmitted)
    if created is None:
        if check_cancelled is not None:
            check_cancelled()
        request_options: _RequestOptions = {"admission_id": admission_id} if admission_id is not None else {}
        if verification_targets:
            request_options.update(verification_targets=verification_targets, verification_owner=verification_owner)
        created = create_request(
            item,
            chat_id,
            message_id,
            origin=origin,
            user_id=user_id,
            **request_options,
        )
        request_id = int(created.get("id") or 0)
        if not request_id:
            raise DownloadRequestCreationError()
        if verification_targets and not created["created"] and created["status"] == "pending":
            # 创建竞争被另一个 pending 请求接管时，也须先确认本次意图已绑定。
            registration = agent_download_verification_repo.enqueue_agent_download_verification(
                request_id, targets=verification_targets, owner=verification_owner, chat_id=chat_id,
            )
            if registration not in {"queued", "existing"}:
                raise IndexerValidationError(public_message="复核目标未能登记，未提交下载")
    try:
        result = None
        if append_to is None:
            result = dispatch_request(request_id, dispatch_target, **dispatch_kwargs)
            if result.get("duplicate"):
                # 相同资源的另一个目标可能先认领刚建好的请求。重读实际后端，
                # 沿统一补投入口认领尚未开始的目标，避免把整单当作重复。
                current = download_requests_repo.get_download_request(request_id)
                if current is not None:
                    unstarted = (download_requests_repo.unsubmitted_download_targets(current, dispatch_target, retry_failed=False)
                                 if current["status"] in {"submitting", "submitted", "downloading", "manual_review"} else ())
                    if unstarted:
                        append_to = current
                        dispatch_target = _target_name(unstarted)
                    else:
                        result = _duplicate_dispatch_result(current, target)
        if append_to is not None:
            if (dispatch_target in {"guangya", "both"} and item.kind == append_to["kind"] == "http"
                    and item.torrent_data and append_to["torrent_data"] is None
                    and item.source_value == append_to["source_value"]):
                dispatch_kwargs["prepared_input"] = item
            result = dispatch_missing_targets(request_id, dispatch_target, **dispatch_kwargs)
            if not result.get("handled") or target != dispatch_target:
                current = download_requests_repo.get_download_request(request_id)
                if not result.get("handled"):
                    result = _duplicate_dispatch_result(current if current is not None else append_to, target)
                elif current is not None:
                    review_stages = download_requests_repo.download_request_review_stages(current, target=target)
                    if review_stages:
                        # 保留本次结果及原请求另一端已确认的未知事实。
                        result["review_required"] = True
                        result["unknown_targets"] = [*(result.get("unknown_targets") or ()),
                                                     *_recorded_unknown_targets(review_stages)]
    except asyncio.CancelledError:
        if created.get("created"):
            download_requests_repo.cancel_pending_download_request(request_id, error="操作已取消，未提交下载后端")
        raise
    except Exception as exc:
        # 只将仍持有认领、受理未知的目标转人工核验；已收尾/已取消的
        # 同伴不能因后续目标落盘失败而被覆盖，准入仍沿同一收尾事务同步。
        unknown_error = "下载后端提交结果未知，请先核对下载器，勿直接重复提交"
        for source, prefix in (("qb", "qb"), ("guangya", "gy")):
            if dispatch_target not in {source, "both"}:
                continue
            try:
                unknown_fields: dict[str, Any] = {
                    f"{prefix}_status": "manual_review", "error": f"{source}: {unknown_error}",
                }
                download_requests_repo.finalize_download_request_submission(request_id, (source,), **unknown_fields)
            except Exception as persist_exc:
                logger.error(
                    "下载异常状态持久化失败 request_id=%s type=%s",
                    request_id, type(persist_exc).__name__,
                )
        logger.warning(
            "下载提交结果未知 request_id=%s type=%s",
            request_id, type(exc).__name__,
        )
        try:
            current = download_requests_repo.get_download_request(request_id)
        except Exception as read_exc:
            logger.error(
                "下载异常状态读取失败 request_id=%s type=%s",
                request_id, type(read_exc).__name__,
            )
            current = None
        return created, request_id, {
            "handled": True,
            "ok": False,
            "request_id": request_id,
            "status": str(current["status"] or "manual_review") if current else "manual_review",
            "succeeded": [source for source, prefix in (("qb", "qb"), ("guangya", "gy"))
                          if dispatch_target in {source, "both"} and current is not None
                          and current[f"{prefix}_status"] in {"submitted", "downloading", "completed"}],
            "failed": [],
            "duplicate": False,
            "error": unknown_error,
            "unknown_targets": _recorded_unknown_targets(
                download_requests_repo.download_request_review_stages(current, target=target)
            ) if current is not None else [],
            "review_required": current is None or any(
                current[f"{prefix}_status"] in {"submitting", "outcome_unknown", "manual_review"}
                for source, prefix in (("qb", "qb"), ("guangya", "gy"))
                if dispatch_target in {source, "both"}
            ),
        }
    assert result is not None
    return created, request_id, result


def submit_download_input(
    item: DownloadInput,
    target: str,
    *,
    origin: str,
    chat_id: str = "",
    user_id: str = "",
    message_id: str = "",
    admission_id: int | None = None,
    gy_target_dir: str = "",
    gy_target_name: str = "",
    qb_save_path: str | None = None,
    qb_category: str | None = None,
    qb_runtime_config: dict[str, Any] | None = None,
    qb_task_id_hint: str = "",
    rss_item_id: int | None = None,
    rss_entry_id: int | None = None,
    automatic_rss: bool = False,
    log_path: str | None = None,
    verification_targets: list[dict] | None = None,
    verification_owner: str = "",
    check_cancelled: Callable[[], None] | None = None,
    guangya_credential_generation: int | None = None,
    telegram_thread_id: int | None = None,
) -> dict[str, Any]:
    """持久化并分发一个已规范化下载输入。

    这是非资源站入口（RSS 等）接入统一 ``download_request`` 状态机的
    唯一同步入口。调用方可以读取 ``summary`` 做稳定业务映射；``dispatch``
    仅供同进程内部保留失败分类，不应直接透传给 Web/TG。
    """
    normalized_target = (target or "").strip().lower()
    if normalized_target not in DOWNLOAD_TARGETS:
        raise ValueError("下载目标无效")
    created, request_id, dispatch = _persist_and_dispatch(
        item,
        (origin or "").strip() or "unknown",
        normalized_target,
        chat_id=chat_id,
        user_id=user_id,
        message_id=message_id,
        admission_id=admission_id,
        gy_target_dir=(gy_target_dir or ""),
        gy_target_name=(gy_target_name or ""),
        qb_save_path=qb_save_path,
        qb_category=qb_category,
        qb_runtime_config=qb_runtime_config,
        qb_task_id_hint=(qb_task_id_hint or ""),
        rss_item_id=rss_item_id,
        rss_entry_id=rss_entry_id,
        automatic_rss=automatic_rss,
        log_path=log_path,
        verification_targets=verification_targets,
        verification_owner=verification_owner,
        check_cancelled=check_cancelled,
        guangya_credential_generation=guangya_credential_generation,
        telegram_thread_id=telegram_thread_id,
    )
    return {
        "request_id": request_id,
        "created": bool(created.get("created")),
        "target": normalized_target,
        "summary": public_dispatch_summary(dispatch),
        "dispatch": dispatch,
    }


def direct_url_input(url: str) -> DownloadInput:
    if not isinstance(url, str) or not url.strip() or len(url) > 8192:
        raise ValueError("请提供有效的下载链接（不超过8192字符）")
    routed = route_download_url(url)
    if routed == "guangya_share":
        raise ValueError("光鸭分享链接需要先解析分享内容，再执行转存")
    if routed == "web":
        raise ValueError("这是普通网页链接，不会创建离线下载任务")
    return normalize_download_url(url)


def direct_download_details(item: DownloadInput) -> dict:
    """直接提交前展示的标题与种子清单摘要；不返回 tracker 或下载地址。"""
    from app.repositories.download_requests import safe_download_text

    details: dict[str, Any] = {"kind": item.kind, "title": safe_download_text(item.title)}
    if item.torrent_data:
        manifest = parse_torrent_manifest(item.torrent_data)
        details.update(file_count=len(manifest.files), total_size=sum(file.length for file in manifest.files))
    return details


def preview_direct_download(
    item: DownloadInput, target: str, *, nsfw_source_id: str | None = None,
    route: DownloadRoute | None = None,
) -> tuple[dict, dict]:
    """直接链接或种子的只读预检；共享协议身份与后端就绪事实，不创建请求。"""
    if item.qb_selection is not None:
        if item.kind != "magnet" or not magnet_infohash(item.source_value):
            raise DirectDownloadPreconditionError("qBittorrent 选集需要可核验的磁力链接")
        selection_target = "both" if item.offline_selection is not None else "qb"
        if target != selection_target:
            raise DirectDownloadPreconditionError("选择文件时，请为每个下载目标同时确认选集")
    elif item.offline_selection is not None and target != "guangya":
        raise DirectDownloadPreconditionError("指定离线文件索引时请选择光鸭目标")
    readiness = require_download_target_ready(target)
    route = route or capture_download_route(target)
    preview = {
        "source_type": "direct_url", **direct_download_details(item), "target": target, "backends": readiness,
        "effects": ["创建幂等下载请求", "提交到所选下载后端", "保留后续整理与 STRM 跟踪"],
    }
    snapshot: dict[str, Any] = {"identity": request_key(item), "target": target, "backends": readiness,
                                "target_revision": route.revision(target)}
    if item.artifact_id:
        assert item.torrent_data is not None
        snapshot["artifact"] = {
            "id": item.artifact_id, "size": len(item.torrent_data),
            "sha256": hashlib.sha256(item.torrent_data).hexdigest(),
        }
    if target in {"guangya", "both"}:
        snapshot["guangya_credential_generation"] = route.generation
    if item.offline_selection is not None:
        indexes = item.offline_selection.file_indexes
        snapshot["offline_selection"] = {
            "file_indexes": list(indexes) if item.qb_selection is not None else indexes,
            "manifest_digest": item.offline_selection.manifest_digest,
        }
    if item.qb_selection is not None:
        snapshot["qb_selection"] = {"files": [list(file) for file in item.qb_selection.files]}
    if item.offline_selection is not None or nsfw_source_id is not None:
        snapshot["offline_destination"] = download_target_destination(item, target, nsfw_source_id=nsfw_source_id)
    return preview, snapshot


def submit_direct_download(item: DownloadInput, target: str, *, origin: str,
                           expected_snapshot: dict | None = None,
                           expected_previous_id: int | None = None,
                           check_cancelled: Callable[[], None] | None = None,
                           nsfw_source_id: str | None = None,
                           expected_gy_target_dir: str | None = None,
                           expected_target_revision: str | None = None,
                           telegram_thread_id: int | None = None,
                           chat_id: str = "", user_id: str = "") -> dict:
    """直接链接或种子只准入首次提交；已有活跃请求不会隐式补投失败后端。

    nsfw_source_id 与 TG 的 NSFW 目标一致：只用于光鸭，按当前配置解析为专用整理来源目录。
    """
    destination = download_target_destination(
        item, target, nsfw_source_id=nsfw_source_id, expected_gy_target_dir=expected_gy_target_dir,
    )
    route = capture_download_route(target, expected_revision=expected_target_revision)
    try:
        preview, snapshot = preview_direct_download(item, target, nsfw_source_id=nsfw_source_id, route=route)
    except ValueError as exc:
        raise DirectDownloadPreconditionError(str(exc)) from exc
    if expected_snapshot is not None and snapshot != expected_snapshot:
        raise DownloadSnapshotChanged()
    if item.offline_selection is not None or nsfw_source_id is not None:
        if snapshot["offline_destination"] != destination:
            raise DownloadSnapshotChanged()
    if item.offline_selection is not None:
        # 同一 HTTP 种子的内容等价 key 在创建请求前建立，与默认入口全局去重。
        item = prepare_download_input(item, target)
    if check_cancelled is not None:
        check_cancelled()
    request_options: _RequestOptions = {"user_id": user_id} if user_id else {}
    created = create_request(
        item, chat_id, "", origin=origin, expected_previous_id=expected_previous_id,
        **request_options,
    )
    request_id = int(created["id"])
    try:
        if not created["created"] and (
            expected_previous_id is not None or item.offline_selection is not None or item.qb_selection is not None
        ):
            dispatch = {"duplicate": True, "existing_status": created["status"]}
        else:
            options = route.dispatch_options()
            if telegram_thread_id is not None:
                options["telegram_thread_id"] = telegram_thread_id
                options["telegram_owner"] = (chat_id, user_id)
            if item.offline_selection is not None:
                options["offline_selection"] = item.offline_selection
            if item.qb_selection is not None:
                options["qb_selection"] = item.qb_selection
            dispatch = dispatch_request(
                request_id, target, check_cancelled=check_cancelled, **destination, **options,
            )
    except asyncio.CancelledError:
        if created["created"]:
            download_requests_repo.cancel_pending_download_request(request_id, error="操作已取消，未提交下载后端")
        raise
    summary = public_dispatch_summary(dispatch)
    message = {
        "submitted": "已提交", "partial": "仅部分目标已提交", "duplicate": "未完成提交",
        "manual_review": "受理结果待核对",
    }.get(summary["status"], "未完成提交")
    return {**summary, "request_id": request_id, "created": bool(created["created"]),
            "target": target, "kind": preview["kind"], "source_type": "direct_url",
            "title": preview["title"],
            "summary": f"下载请求 #{request_id} {message}"}


def inspect_offline_download(
    source: str | DownloadInput, *, selection: OfflineFileSelection | None = None,
    file_identities: dict[int, tuple[str, int]] | None = None,
) -> dict:
    item = source if isinstance(source, DownloadInput) else direct_url_input(source)
    return inspect_offline_resource(
        item.source_value, item.title, torrent_data=item.torrent_data, selection=selection, file_identities=file_identities,
    )


def preview_download_url(
    url: str, target: str, *, offline_selection: OfflineFileSelection | None = None,
    qb_selection: QBFileSelection | None = None,
) -> tuple[dict, dict]:
    item = replace(direct_url_input(url), offline_selection=offline_selection, qb_selection=qb_selection)
    return preview_direct_download(item, target)


def submit_download_url(url: str, target: str, *, origin: str,
                        expected_snapshot: dict | None = None,
                        check_cancelled: Callable[[], None] | None = None,
                        offline_selection: OfflineFileSelection | None = None,
                        qb_selection: QBFileSelection | None = None) -> dict:
    item = replace(direct_url_input(url), offline_selection=offline_selection, qb_selection=qb_selection)
    return submit_direct_download(item, target, origin=origin,
                                  expected_snapshot=expected_snapshot, check_cancelled=check_cancelled)


@dataclass(frozen=True)
class _ResolvedIndexerDownload:
    item: DownloadInput
    snapshot: dict
    destination: dict


async def _resolve_indexer_download(service, result_id: str, target: str, *, scope: str,
                                    expected_snapshot: dict | None,
                                    expected_target_revision: str | None = None,
                                    check_cancelled: Callable[[], None] | None = None) -> _ResolvedIndexerDownload:
    """只读解析成规范下载输入并复验冻结事实；不创建请求或提交后端。"""
    if check_cancelled is not None:
        check_cancelled()
    stored, resolved = await _resolve(service, result_id, scope=scope)
    if check_cancelled is not None:
        check_cancelled()
    item = await _resolved_download_input(service, stored, resolved)
    if check_cancelled is not None:
        check_cancelled()
    # 解析可能等待网络；在远端写入之前复验一次，随后只使用这份目录事实。
    snapshot = preflight_indexer_download(service, result_id, target, scope=scope)
    if expected_target_revision is not None and snapshot["target_revision"] != expected_target_revision:
        raise DownloadSnapshotChanged()
    if expected_snapshot is not None and snapshot != expected_snapshot:
        raise DownloadSnapshotChanged()
    destination = dict(snapshot["destination"])
    if snapshot["routing"]:
        from app.modules.offline import OfflineRules, analyze_offline_url

        rules = replace(OfflineRules.from_config(), **snapshot["routing"])
        decision = analyze_offline_url(item.source_value, item.title, rules, content_type=item.content_type)
        destination.update(gy_target_dir=decision.target_dir_id, gy_target_name=decision.target_dir_name)
    return _ResolvedIndexerDownload(item, snapshot, destination)


async def _submit_indexer_download(
    service, resolved: _ResolvedIndexerDownload, *,
    scope: str, origin_namespace: str,
    check_cancelled: Callable[[], None] | None = None,
    before_submit: Callable[[], Awaitable[str]] | None = None,
    **options,
) -> dict[str, Any]:
    if check_cancelled is not None:
        check_cancelled()
        options["check_cancelled"] = check_cancelled
    snapshot = resolved.snapshot
    target = snapshot["target"]
    route = capture_download_route(target)
    if preflight_indexer_download(service, snapshot["result_id"], target, scope=scope, route=route) != snapshot:
        raise DownloadSnapshotChanged()
    if before_submit is not None:
        # 解析和预检均已结束，订阅在此原子认领才进入不可撤销的提交阶段。
        rejection = await before_submit()
        if rejection:
            return {**_failed_download_result(snapshot["result_id"], target, rejection), "status": "cancelled"}
    options.update(route.dispatch_options())
    submitted = await asyncio.to_thread(
        submit_download_input, resolved.item, target,
        origin=f"{origin_namespace}:{snapshot['site_id']}", **resolved.destination, **options,
    )
    request_id = int(submitted["request_id"])
    public = submitted["summary"]
    duplicate = public["duplicate"]
    succeeded = public["succeeded"]
    failed = public["failed"]
    status = public["status"]
    error = public["error"]
    response = {
        "result_id": snapshot["result_id"],
        "ok": status in {"submitted", "partial"},
        "request_id": request_id,
        "created": bool(submitted["created"]),
        "target": target,
        "status": status,
        "succeeded": succeeded,
        "failed": failed,
        "duplicate": duplicate,
        "error": error,
    }
    if duplicate:
        response.update({
            "existing_status": public.get("existing_status", ""),
            "can_resubmit": bool(public.get("can_resubmit")),
            "resubmit_target": public.get("resubmit_target", ""),
        })
    if public.get("review_required"):
        response["review_required"] = True
    if unknown_targets := [source for source in public.get("unknown_targets", ()) if target in (source, "both")]:
        response["unknown_targets"] = unknown_targets
    return response


def _attach_download_verification(items: list[dict], owner: str) -> None:
    """在整批提交收束后，每个确切请求只读取一次公开复核状态。"""
    statuses: dict[int, dict] = {}
    for item in items:
        request_id = item.get("request_id")
        if not request_id:
            continue
        if request_id not in statuses:
            try:
                job = agent_download_verification_repo.get_agent_download_verification(request_id)
                if job is not None and job["owner"] == owner:
                    status = {"status": job["status"], "target_count": len(job["targets"])}
                else:
                    status = {"status": "conflict" if job else "not_registered", "target_count": 0}
            except Exception:
                # 展示读取失败不能改写已受理回执；意图已在请求提交前保存。
                status = {"status": "unavailable", "target_count": 0}
            statuses[request_id] = status
        item["library_verification"] = dict(statuses[request_id])


def _indexer_download_error(result_id: str, target: str, exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, HttpError):
        error = exc.public_message
    elif isinstance(exc, InvalidDownloadData):
        error = "资源下载数据无效"
    elif isinstance(exc, DownloadRequestCreationError):
        error = "下载请求创建失败"
    else:
        error = "下载处理失败"
    result = _failed_download_result(result_id, target, error)
    if isinstance(exc, (IndexerResultExpired, IndexerResultNotFound)):
        result["code"] = exc.code
    if isinstance(exc, DownloadSnapshotChanged):
        result["pre_submission_failure"] = True
    return result


async def download_indexer_result(
    service,
    result_id: str,
    target: str,
    *,
    chat_id: str = "",
    user_id: str = "",
    message_id: str = "",
    admission_id: int | None = None,
    origin_namespace: str = "indexer",
    scope: str = "manual",
    expected_snapshot: dict | None = None,
    expected_target_revision: str | None = None,
    telegram_thread_id: int | None = None,
    verification_targets: list[dict] | None = None,
    verification_owner: str = "",
    before_submit: Callable[[], Awaitable[str]] | None = None,
    _public_errors: bool = False,
) -> dict[str, Any]:
    """单项入口与整批下载共用只读解析、冻结复验和真实提交。"""
    normalized_target = (target or "").strip().lower()
    if normalized_target not in DOWNLOAD_TARGETS:
        return _failed_download_result(result_id, normalized_target, "下载目标无效")
    namespace = (origin_namespace or "").strip().lower()
    if namespace not in {"indexer", "agent"}:
        raise IndexerValidationError("invalid download origin namespace")
    if expected_target_revision is None and expected_snapshot is None:
        expected_target_revision = download_target_revision(normalized_target)
    async with _download_limiter():
        try:
            resolved = await _resolve_indexer_download(service, result_id, normalized_target,
                scope=scope, expected_snapshot=expected_snapshot, expected_target_revision=expected_target_revision)
        except (HttpError, InvalidDownloadData) as exc:
            if not _public_errors:
                raise
            return {**_indexer_download_error(result_id, normalized_target, exc), "pre_submission_failure": True}
        admission_options: _RequestOptions = {"admission_id": admission_id} if admission_id is not None else {}
        response = await _submit_indexer_download(service, resolved, scope=scope, origin_namespace=namespace,
            chat_id=chat_id, user_id=user_id, message_id=message_id,
            before_submit=before_submit, telegram_thread_id=telegram_thread_id, **admission_options,
            verification_targets=verification_targets, verification_owner=verification_owner)
    if verification_targets:
        _attach_download_verification([response], verification_owner)
    return response


async def download_indexer_result_public(
    service,
    result_id: str,
    target: str,
    *,
    chat_id: str = "",
    user_id: str = "",
    message_id: str = "",
    admission_id: int | None = None,
    origin_namespace: str = "indexer",
    scope: str = "manual",
    expected_snapshot: dict | None = None,
    expected_target_revision: str | None = None,
    telegram_thread_id: int | None = None,
    verification_targets: list[dict] | None = None,
    verification_owner: str = "",
    before_submit: Callable[[], Awaitable[str]] | None = None,
) -> dict[str, Any]:
    """返回适合 Web/TG/Agent 展示的稳定错误契约，不泄露上游细节。"""
    try:
        return await download_indexer_result(
            service,
            result_id,
            target,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            origin_namespace=origin_namespace,
            scope=scope,
            expected_snapshot=expected_snapshot,
            expected_target_revision=expected_target_revision,
            telegram_thread_id=telegram_thread_id,
            verification_targets=verification_targets,
            verification_owner=verification_owner,
            admission_id=admission_id,
            before_submit=before_submit,
            _public_errors=True,
        )
    except Exception as exc:
        return _indexer_download_error(result_id, target, exc)


def _converge_batch_duplicates(items: list[dict[str, Any]]) -> int:
    """仅关联同批、同请求、同目标的唯一实际提交结果，不查询全局任务。

    duplicate/ok/created 仍描述本候选未再次提交；batch_result 描述关联的
    提交结果（submitted 并非下载完成），existing_status 不再保留瞬时快照。
    不从结果推断新的重试授权；有多个实际提交结果时不猜测其先后顺序。
    """
    outcomes = {
        "submitted": "已受理（不代表下载完成）",
        "partial": "部分下载目标成功，其余失败",
        "manual_review": "提交结果待核对，勿直接重复提交",
        "failed": "提交失败",
    }
    completed: dict[tuple[int | None, str | None], list[dict[str, Any]]] = {}
    for item in items:
        request_id = item.get("request_id")
        if (
            isinstance(request_id, int)
            and not isinstance(request_id, bool)
            and request_id > 0
            and item.get("target") in DOWNLOAD_TARGETS
            and not item.get("duplicate")
            and item.get("status") in outcomes
        ):
            completed.setdefault((request_id, item["target"]), []).append(item)

    merged = 0
    for item in items:
        if not item.get("duplicate"):
            continue
        matches = completed.get((item.get("request_id"), item.get("target")), [])
        if len(matches) != 1:
            continue
        final = matches[0]
        item["batch_result"] = {
            key: final.get(key)
            for key in ("result_id", "status", "succeeded", "failed", "error")
        }
        if final.get("unknown_targets"):
            item["batch_result"]["unknown_targets"] = list(final["unknown_targets"])
        item["existing_status"] = final["status"]
        item["can_resubmit"] = False
        item["resubmit_target"] = ""
        if final["status"] == "manual_review":
            item["review_required"] = True
        else:
            item.pop("review_required", None)
        item["error"] = f"已合并到同批下载请求，未新增任务；{outcomes[final['status']]}"
        merged += 1
    return merged


def count_indexer_downloads_requiring_review(items: Iterable[Mapping[str, Any]]) -> int:
    return len({(item.get("request_id") or item.get("result_id"), item.get("target")) for item in items
                if item.get("status") == "manual_review" or item.get("review_required") is True})


async def submit_indexer_download_batch(
    service, result_ids: list[str], target: str, *, expected_snapshot: dict,
    origin_namespace: str = "indexer", scope: str = "manual",
    verification_targets: dict[str, list[dict]] | None = None,
    verification_owner: str = "",
    check_cancelled: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """复验整批冻结事实后逐项提交；复用下载限流与幂等，不回滚或重投。

    返回有序逐项回执和批量计数；accepted 仅代表受理，不代表下载完成。
    取消继续向调用方传播，已经开始的后端提交仍以原下载请求回执为准。
    """
    if check_cancelled is not None:
        check_cancelled()
    snapshot = preflight_indexer_download_batch(service, result_ids, target, scope=scope)
    if snapshot != expected_snapshot:
        raise DownloadSnapshotChanged(public_message="资源集合或下载配置已变化，请重新预检")
    if verification_targets and (set(verification_targets) - set(result_ids) or not verification_owner):
        raise IndexerValidationError("复核目标或归属不属于本批下载")
    from app.agent.owner_routes import parse_telegram_owner_route

    route = parse_telegram_owner_route(verification_owner) if verification_targets else None
    namespace = (origin_namespace or "").strip().lower()
    if namespace not in {"indexer", "agent"}:
        raise IndexerValidationError("invalid download origin namespace")

    async def resolve(item):
        async with _download_limiter():
            return await _resolve_indexer_download(service, item["result_id"], target,
                scope=scope, expected_snapshot=item, check_cancelled=check_cancelled)

    resolved = await asyncio.gather(*(resolve(item) for item in snapshot["resources"]), return_exceptions=True)
    if verification_targets:
        if check_cancelled is not None:
            check_cancelled()
        await asyncio.to_thread(recheck_download_verifications, verification_targets)
    groups: list[tuple[set[str], list[int]]] = []
    for index, value in enumerate(resolved):
        if isinstance(value, BaseException):
            if not isinstance(value, Exception):
                raise value
            continue
        if not verification_targets:
            continue
        canonical_keys = request_keys(value.item)
        keys = set(canonical_keys)
        # URL 只是来源别名，不能把内容已经改变的 HTTP 资源合并为同一个包。
        if len(keys) > 1:
            keys.discard(request_source_alias_key(value.item))
        existing = _existing_download_request(value.item, canonical_keys)
        if existing is not None:
            keys.add(f"request:{existing['id']}")
        members = [index]
        for group in list(groups):
            if keys & group[0]:
                keys.update(group[0])
                members.extend(group[1])
                groups.remove(group)
        groups.append((keys, members))
    goals: dict[int, list[dict]] = {}
    for _keys, members in groups:
        targets: list[dict] = []
        for index in sorted(members):
            for proof in (verification_targets or {}).get(snapshot["resources"][index]["result_id"], []):
                if proof not in targets:
                    targets.append(proof)
        if targets:
            goals.update((index, targets) for index in members)

    async def submit(index, value):
        result_id = snapshot["resources"][index]["result_id"]
        if isinstance(value, BaseException):
            response = _indexer_download_error(result_id, target, value)
            if isinstance(value, (HttpError, InvalidDownloadData)):
                response["pre_submission_failure"] = True
            return response
        async with _download_limiter():
            try:
                return await _submit_indexer_download(service, value, scope=scope, origin_namespace=namespace,
                    verification_targets=goals.get(index), verification_owner=verification_owner,
                    check_cancelled=check_cancelled,
                    chat_id=route.chat_id if route else "")
            except Exception as exc:
                return _indexer_download_error(result_id, target, exc)

    items = list(await asyncio.gather(*(submit(index, value) for index, value in enumerate(resolved))))
    merged = _converge_batch_duplicates(items)
    _attach_download_verification([item for index, item in enumerate(items) if index in goals], verification_owner)
    counts = Counter(item.get("status") for item in items)
    accepted = counts["submitted"] + counts["partial"]
    review_required = count_indexer_downloads_requiring_review(items)
    unaccepted = len(items) - merged - accepted
    if (
        accepted
        and not counts["failed"]
        and counts["duplicate"] == merged
        and not counts["partial"]
        and not review_required
    ):
        status, summary = "accepted", f"{accepted} 个下载任务已提交"
    elif accepted:
        status, summary = (
            "partial",
            f"批量提交完成：{accepted} 个已受理，{unaccepted} 个未受理",
        )
    elif review_required:
        status, summary = (
            "review_required",
            f"{review_required} 个下载任务提交结果待核对",
        )
    elif counts["duplicate"] and not counts["failed"]:
        status, summary = "conflict", "所选资源均已提交或正在处理中"
    else:
        status, summary = "unavailable", "批量资源提交未成功"
    if counts["partial"]:
        summary += f"；{counts['partial']} 个任务仅部分下载目标成功"
    if merged:
        summary += f"；{merged} 个同批重复候选已合并（未新增任务）"
    return {
        "ok": bool(accepted), "status": status, "summary": summary,
        "target": target, "total": len(items), "succeeded": accepted,
        "review_required": review_required, "failed": counts["failed"],
        "duplicate": counts["duplicate"], "merged": merged, "items": items,
        "error": (
            "部分下载任务提交结果待核对，请先核对下载器，勿直接重复提交。" if review_required else
            "部分下载目标提交失败。" if counts["partial"] else
            "部分或全部资源未被下载后端接受。" if unaccepted else ""
        ),
    }
