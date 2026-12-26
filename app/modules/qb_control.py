"""qBittorrent 控制入口共用的本地整理写入边界。"""
from __future__ import annotations

import re
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager
from typing import Any

from app import config
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.clients.qbittorrent import QBittorrentClient, close_qbittorrent_client
from app.logger import get_logger
from app.modules.local_media_models import qb_tracking_identities
from app.modules.process_lock import CrossProcessLock
from app.modules.web_secret import signed_context_fingerprint

logger = get_logger(__name__)
QB_PAUSED_STATES = frozenset({"paused", "pauseddl", "pausedup", "stopped", "stoppeddl", "stoppedup"})
_QB_SETTINGS = ("QB_URL", "QB_USERNAME", "QB_PASSWORD", "QB_API_KEY")
QB_DOWNLOAD_KEYS = (*_QB_SETTINGS, "QB_CATEGORY")


def qb_download_runtime(values: Mapping[str, str]) -> dict[str, Any]:
    """一次读取的提交参数，仅交给当前调用的下载客户端，不进票据。"""
    return {
        "url": values["QB_URL"].strip(), "username": values["QB_USERNAME"],
        "password": values["QB_PASSWORD"], "api_key": values["QB_API_KEY"],
        "category": values["QB_CATEGORY"], "timeout": 10,
    }


class QBControlStale(RuntimeError):
    """确认过的下载器或任务身份已变化，尚未执行控制操作。"""


def qb_profile_revision(values: Mapping[str, Any]) -> str:
    return signed_context_fingerprint({
        "profile_ref": "configured:qbittorrent",
        "url": str(values.get("QB_URL") or "").strip().rstrip("/"),
        "username": str(values.get("QB_USERNAME") or "").strip(),
        "password": str(values.get("QB_PASSWORD") or ""),
        "api_key": str(values.get("QB_API_KEY") or "").strip(),
    }, domain="provider-profile-revision")


def configured_qb_client(values: Mapping[str, Any]) -> QBittorrentClient:
    url, username, password, api_key = (str(values.get(key) or "") for key in _QB_SETTINGS)
    if not url.strip() or (not api_key.strip() and not (username.strip() and password)):
        raise ValueError("qBittorrent 尚未配置")
    return QBittorrentClient(url=url.strip(), username=username.strip(), password=password,
                            api_key=api_key.strip(), timeout=10)


def _control_hashes(operation: str, hashes: list[str]) -> list[str]:
    if operation not in {"pause", "resume", "delete"}:
        raise ValueError("不支持的 qBittorrent 控制操作")
    if (not isinstance(hashes, list) or not 1 <= len(hashes) <= 20
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value.strip())
                   for value in hashes)):
        raise ValueError("hashes 必须包含 1 到 20 个真实 qB 任务 hash")
    return sorted({value.strip().lower() for value in hashes})


def _selected_tasks(client: QBittorrentClient, hashes: list[str]) -> list[Any]:
    wanted = set(hashes)
    return sorted((task for task in client.list_torrents() if task.hash.lower() in wanted),
                  key=lambda task: task.hash.lower())


def _task_identity(task) -> dict[str, Any]:
    # 下载进度/运行状态可以自然变化；同 hash 重新添加或改名不沿用旧确认。
    return {"hash": task.hash.lower(), "name": task.name, "size": task.size, "added_on": task.added_on}


def qb_task_control_revision(task, *, profile_revision: str) -> str:
    """公开列表中的任务版本，绑定实际下载器和任务实例。"""
    revision = signed_context_fingerprint({
        "profile": profile_revision, "task": _task_identity(task),
        "save_path": task.save_path, "content_path": task.content_path,
        "submission_tag": task.submission_tag,
    }, domain="qb-task-control")
    return f"{profile_revision}.{revision}"


def verify_qb_control_tasks(
    client: QBittorrentClient, expected: Mapping[str, str], *, profile_revision: str,
) -> list[Any]:
    """调用方持有控制写锁；后续删除沿用此次实际观测的任务。"""
    if any(revision.partition(".")[0] != profile_revision for revision in expected.values()):
        raise QBControlStale("qBittorrent 配置已变化，请刷新后重新确认")
    tasks = _selected_tasks(client, list(expected))
    observed = {task.hash.lower(): qb_task_control_revision(task, profile_revision=profile_revision) for task in tasks}
    if len(tasks) != len(expected) or observed != expected or any(not task.added_on for task in tasks):
        raise QBControlStale("所选 qBittorrent 任务已变化或无法核实，请刷新后重新确认")
    return tasks


def prepare_qb_control(operation: str, hashes: list[str]) -> dict[str, Any]:
    """只读冻结真实任务和下载器配置；不新增任务或持久状态。"""
    hashes = _control_hashes(operation, hashes)
    settings = config.get_many(_QB_SETTINGS)
    client = configured_qb_client(settings)
    try:
        tasks = _selected_tasks(client, hashes)
        if len(tasks) != len(hashes):
            raise QBControlStale("部分 qBittorrent 任务已不存在，请重新查询")
        assert_qb_control_allowed(hashes, operation=operation)
        return {"operation": operation, "profile_revision": qb_profile_revision(settings),
                "targets": [_task_identity(task) for task in tasks]}
    finally:
        close_qbittorrent_client(client)


def execute_qb_control(snapshot: dict[str, Any], *,
                       cancel_check: Callable[[], None] | None = None) -> dict[str, Any]:
    """原确认快照只提交一次；同一控制锁内复验、安全检查、写入和真实状态读回。"""
    operation = snapshot["operation"]
    hashes = _control_hashes(operation, [item["hash"] for item in snapshot["targets"]])
    if cancel_check:
        cancel_check()
    settings = config.get_many(_QB_SETTINGS)
    if qb_profile_revision(settings) != snapshot["profile_revision"]:
        raise QBControlStale("qBittorrent 配置已变化，请重新预检")
    action = {"pause": "暂停", "resume": "恢复", "delete": "移除并保留文件"}[operation]
    receipt = {"operation": operation, "hashes": hashes, "affected": len(hashes),
               "delete_files": False, "verification": "unknown", "observed_count": 0}
    with qb_control_write_lease():
        if cancel_check:
            cancel_check()
        client = configured_qb_client(settings)
        try:
            tasks = _selected_tasks(client, hashes)
            if [_task_identity(task) for task in tasks] != snapshot["targets"]:
                raise QBControlStale("qBittorrent 任务已变化，请重新查询后确认")
            assert_qb_control_allowed(hashes, operation=operation)
            if cancel_check:
                cancel_check()
            try:
                if operation == "delete":
                    receipt["tracking_stopped"] = remove_qb_tasks(client, hashes, observed_tasks=tasks)
                    accepted = True
                else:
                    method = client.pause_torrents if operation == "pause" else client.resume_torrents
                    accepted = method("|".join(hashes))
            except QBControlSafetyUnavailable:
                raise  # remove 的本地取消意图未能落盘，尚未向 qB 发出写请求。
            except QBTaskRemovalUnconfirmed as exc:
                return {**receipt, "ok": False, "status": "outcome_unknown", "accepted": None,
                        "summary": str(exc), "tracking_stopped": exc.tracking_stopped}
            except Exception as exc:
                logger.warning("qBittorrent 写请求结果未知 type=%s", type(exc).__name__)
                accepted = None
            if not accepted:
                return {**receipt, "ok": False, "status": "outcome_unknown", "accepted": None,
                        "summary": f"qBittorrent {action}结果未知，请核对实时任务，勿重复提交",
                        "tracking_stopped": False}
            try:
                after = _selected_tasks(client, hashes)
            except Exception as exc:
                logger.warning("qBittorrent 写后状态读取失败 type=%s", type(exc).__name__)
                return {**receipt, "ok": False, "status": "outcome_unknown", "accepted": True,
                        "summary": f"qBittorrent 已接受{action}请求，但状态读取失败；请核对实时任务，勿重复提交"}
            if operation == "delete":
                verification = "verified" if not after else "pending"
            elif len(after) != len(hashes):
                verification = "partial"
            else:
                states = {task.state.strip().lower() for task in after}
                verified = (states <= QB_PAUSED_STATES if operation == "pause"
                            else not states.intersection(QB_PAUSED_STATES | {"", "unknown", "error", "missingfiles"}))
                verification = "verified" if verified else "pending"
            return {**receipt, "ok": True, "accepted": True, "verification": verification,
                    "status": "completed" if verification == "verified" else "accepted",
                    "observed_count": len(after),
                    "summary": f"qBittorrent 已核验 {len(hashes)} 个任务的{action}结果" if verification == "verified"
                               else f"qBittorrent 已接受 {len(hashes)} 个任务的{action}请求，状态尚未全部核验"}
        finally:
            close_qbittorrent_client(client)

# 本地整理先取 local-media-pipeline-write，再排他取得 qb-control-write。
# 派发和移除按 qb-control-write -> qb-submit-<hash> 的顺序取得锁。
_QB_CONTROL_LOCK_NAME = "qb-control-write"
_QB_CONTROL_WRITE_LOCK = CrossProcessLock(_QB_CONTROL_LOCK_NAME)


class QBControlConflict(RuntimeError):
    """qB 操作会干扰正在提交的本地媒体事务。"""


class QBControlSafetyUnavailable(QBControlConflict):
    """无法读取本地整理安全状态，破坏性 qB 操作必须失败关闭。"""


@contextmanager
def qb_control_write_lease(*, shared: bool = False) -> Generator[None, None, None]:
    """共用 qB 写入闸门。已知身份的派发可共享，控制和本地文件写入排他。

    安全检查、qB 请求与对应的文件操作或受理落库都在各自的 lease 内完成。
    """
    lock = CrossProcessLock(_QB_CONTROL_LOCK_NAME, shared=True) if shared else _QB_CONTROL_WRITE_LOCK
    try:
        acquired = lock.acquire(blocking=True)
    except OSError as exc:
        raise QBControlSafetyUnavailable("qB 控制写入队列暂不可用，请稍后重试") from exc
    if not acquired:  # blocking=True 正常不会返回 False，仅作防御。
        raise QBControlSafetyUnavailable("qB 控制写入队列暂不可用，请稍后重试")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def qb_submission_write_lease(hashes: Iterable[str]) -> Generator[None, None, None]:
    """既与本地文件写入互斥，也保留不同 hash 的派发并发。"""
    with qb_control_write_lease(shared=True), _qb_task_write_lease(hashes):
        yield


@contextmanager
def _qb_task_write_lease(hashes: Iterable[str]) -> Generator[None, None, None]:
    """调用方已持有共享或排他控制锁，按稳定顺序取得任务锁。"""
    with ExitStack() as held:
        for task_id in sorted({value.strip().lower() for value in hashes}):
            lock = CrossProcessLock(f"qb-submit-{task_id}")
            try:
                acquired = lock.acquire(blocking=True)
            except OSError as exc:
                raise QBControlSafetyUnavailable("qB 提交状态暂不可用，请稍后重试") from exc
            if not acquired:
                raise QBControlSafetyUnavailable("qB 提交状态暂不可用，请稍后重试")
            held.callback(lock.release)
        yield


def assert_qb_control_allowed(hashes: Iterable[str], *, operation: str) -> None:
    """在 qB writer lease 内校验恢复/移除是否会撞上本地整理。

    ``pause`` 是单向收紧状态，即使本地安全表暂时不可读也允许执行；
    ``resume``/``delete`` 会重新激活或移除任务，安全状态不可读时必须拒绝。
    """
    normalized_operation = (operation or "").strip().casefold()
    if normalized_operation == "pause":
        return
    if normalized_operation not in {"resume", "delete"}:
        raise ValueError("不支持的 qBittorrent 控制操作")
    try:
        conflicts = local_media_repo.list_local_media_qb_write_conflicts(list(hashes))
    except Exception as exc:
        logger.error(
            "qB 控制安全状态读取失败 operation=%s type=%s",
            normalized_operation,
            type(exc).__name__,
        )
        raise QBControlSafetyUnavailable(
            "本地整理安全状态暂不可用，已拒绝恢复或移除 qB 任务"
        ) from exc
    if conflicts:
        raise QBControlConflict(
            "所选下载任务正在执行本地整理写入，请等待整理完成后再操作"
        )


class QBTaskRemovalUnconfirmed(RuntimeError):
    """远端移除未确认，携带实际落盘的本地停止结果。"""

    def __init__(self, tracking_stopped: bool) -> None:
        self.tracking_stopped = tracking_stopped
        local_result = "相关下载或待入库任务的本地跟踪已停止，但 " if tracking_stopped else ""
        super().__init__(
            f"{local_result}qB 任务移除未确认；请核对 qB 实时任务。"
            "不会删除已下载文件，也不会重新提交下载。"
        )


def remove_qb_tasks(client, hashes: Iterable[str], *, observed_tasks: list[Any] | None = None) -> bool:
    """Web / Agent 的用户移除共用入口；调用方必须持有 qB writer lease。

    本地入库完成后的自动删种不能走此入口：那是成功收尾，不是用户取消。
    先落盘停止跟踪意图，防止远端成功、回包丢失或重启后旧请求再次告警。
    正常返回表示 qB 已受理移除，布尔值表示本次是否停止了本地跟踪。
    """
    normalized = list(dict.fromkeys((value or "").strip().lower() for value in hashes))
    with _qb_task_write_lease(normalized):
        identities = None
        if observed_tasks is None:
            try:
                observed_tasks = _selected_tasks(client, normalized)
            except Exception as exc:
                logger.info("移除前无法读取 qB 任务身份 type=%s", type(exc).__name__)
        if observed_tasks is not None:
            url = getattr(client, "url", "")
            identities = {
                task.hash.strip().lower(): qb_tracking_identities(task, url)
                for task in observed_tasks
            }
        try:
            changed = download_requests_repo.cancel_qb_download_tracking(normalized, observed_identities=identities)
        except download_requests_repo.QBRemovalIdentityUnavailable as exc:
            raise QBControlSafetyUnavailable(str(exc)) from exc
        except Exception as exc:
            raise QBControlSafetyUnavailable("下载跟踪状态暂不可用，未执行 qB 任务移除") from exc
        if changed:
            logger.info("用户移除 qB 任务，已停止 %s 条下载或待入库请求的跟踪", len(changed))
        try:
            if not client.delete_torrents("|".join(normalized), delete_files=False):
                raise RuntimeError("qB 未确认接收任务移除")
        except Exception as exc:
            raise QBTaskRemovalUnconfirmed(bool(changed)) from exc
    return bool(changed)
