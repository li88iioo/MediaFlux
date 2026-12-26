"""qBittorrent 客户端（基于 Web API，公开标准）。

认证：用户名/密码登录获取 cookie，或使用 API Key（Bearer 头）。
下载目录：支持多条分类目录。
"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Optional, TypeGuard
from urllib.parse import quote
from uuid import uuid4

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from app.logger import get_logger

logger = get_logger(__name__)

_QB_SELECTION_API_VERSION = (2, 11, 9)
_QB_METADATA_WAIT_SECONDS = 20.0
_QB_VISIBILITY_WAIT_SECONDS = 5.0
_QB_SELECTION_POLL_SECONDS = 0.5
_QB_STOPPED_STATES = {"stoppeddl", "stoppedup"}
_QB_SELECTION_UNKNOWN = "qb_selection_outcome_unknown"
_QB_DOWNLOAD_TAG_PREFIX = "mediaflux-download-"


def _valid_file_identity(file: tuple[object, object]) -> TypeGuard[tuple[str, int]]:
    path, size = file
    return (
        isinstance(path, str) and type(size) is int and size >= 0
        and not re.search(r"[\\\x00-\x1f\x7f]|^[a-zA-Z]:", path)
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


@dataclass(frozen=True, slots=True)
class QBFileSelection:
    """已确认的相对路径或文件名及字节数，不使用另一下载器的文件索引。"""

    files: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.files, (tuple, list)) or not self.files:
            raise ValueError("qBittorrent 选集需要非空的文件名和字节数")
        files = []
        for file in self.files:
            if not isinstance(file, (list, tuple)) or len(file) != 2:
                raise ValueError("qBittorrent 选集文件名或字节数无效")
            identity = (file[0], file[1])
            if not _valid_file_identity(identity):
                raise ValueError("qBittorrent 选集文件名或字节数无效")
            files.append(identity)
        if len(set(files)) != len(files):
            raise ValueError("qBittorrent 选集包含重复文件")
        object.__setattr__(self, "files", tuple(sorted(files)))

    def indexes(self, files: dict[int, tuple[str, int]]) -> set[int]:
        expected = set(self.files)
        matches: dict[tuple[str, int], set[int]] = {}
        for index, (path, size) in files.items():
            # 光鸭有时仅提供文件名，qB 还可能多一层种子根目录。
            _, _, relative = path.partition("/")
            basename = path.rsplit("/", 1)[-1]
            for key in {(path, size), (relative, size), (basename, size)} & expected:
                matches.setdefault(key, set()).add(index)
        if len(matches) != len(expected) or any(len(indexes) != 1 for indexes in matches.values()):
            raise ValueError("qBittorrent 清单无法唯一匹配选集")
        indexes = set().union(*matches.values())
        if len(indexes) != len(expected):
            raise ValueError("qBittorrent 选集匹配到同一文件")
        return indexes


def validate_qb_url(value: str) -> str:
    from app.modules.media_proxy import validate_upstream_url

    try:
        return validate_upstream_url(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("请输入安全有效的 qBittorrent HTTP(S) 地址") from exc


def close_qbittorrent_client(client: object | None) -> None:
    """尽力释放短生命周期 qB Client，不让清理异常覆盖业务结果。"""
    if client is None:
        return
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:
        logger.warning("关闭 qBittorrent HTTP Client 失败 type=%s", type(exc).__name__)


_QB_COMPLETE_STATES = frozenset({
    "uploading",
    "stalledup",
    "queuedup",
    "forcedup",
    "stoppedup",
    "pausedup",
})


def is_qb_torrent_complete(state: str, progress: float) -> bool:
    """仅在 qB 已进入安全做本地入库的上传/停止上传状态时判定完成。"""
    try:
        normalized_progress = max(0.0, min(float(progress or 0), 1.0))
    except (TypeError, ValueError):
        normalized_progress = 0.0
    return (
        normalized_progress >= 1.0
        and (state or "").strip().casefold() in _QB_COMPLETE_STATES
    )


class QBConnectionTestError(RuntimeError):
    """qBittorrent 只读连通性测试的稳定失败分类。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = (code or "connection")


class QBTorrentExportError(RuntimeError):
    """qBittorrent 5.x 种子导出的稳定失败分类。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = (code or "export_failed")


@dataclass(frozen=True)
class TorrentAddResult:
    ok: bool
    failure_code: str = ""
    retryable: bool = False
    task_ids: tuple[str, ...] = ()
    observed: TorrentTask | None = None
    submission_tag: str = ""


@dataclass
class TorrentTask:
    hash: str
    name: str
    progress: float
    state: str
    save_path: str
    content_path: str
    size: int
    downloaded: int
    dlspeed: int
    upspeed: int
    eta: int
    ratio: float
    category: str
    added_on: int

    def __post_init__(self) -> None:
        # qB 提交证据只供跟踪使用，现有 TorrentTask 投影不包含服务端标签。
        self._tracking_tags: str | None = None

    @property
    def tags_reported(self) -> bool:
        return self._tracking_tags is not None

    @property
    def submission_tag(self) -> str:
        tags = [tag for value in (self._tracking_tags or "").split(",")
                if (tag := value.strip()).startswith(_QB_DOWNLOAD_TAG_PREFIX)]
        return tags[0] if len(tags) == 1 else ""

    @classmethod
    def from_info(cls, info: dict) -> TorrentTask:
        task = cls(
            hash=info["hash"], name=info["name"], progress=info.get("progress", 0),
            state=info.get("state", ""), save_path=info.get("save_path", ""),
            content_path=info.get("content_path", ""), size=info.get("size", 0),
            downloaded=info.get("downloaded", 0), dlspeed=info.get("dlspeed", 0),
            upspeed=info.get("upspeed", 0), eta=info.get("eta", 0), ratio=info.get("ratio", 0),
            category=info.get("category", ""), added_on=info.get("added_on", 0),
        )
        if isinstance(info.get("tags"), str):
            task._tracking_tags = info["tags"]
        return task


@dataclass
class TorrentFile:
    index: int
    name: str
    size: int
    progress: float
    priority: int | None = None


@dataclass
class TransferInfo:
    connection_status: str = "disconnected"
    dl_info_speed: int = 0
    dl_info_data: int = 0
    up_info_speed: int = 0
    up_info_data: int = 0
    dl_rate_limit: int = 0
    up_rate_limit: int = 0
    dht_nodes: int = 0


class QBittorrentClient:
    def __init__(self, url: str, username: str = "", password: str = "",
                 api_key: str = "", timeout: int = 10):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.api_key = api_key
        self.timeout = timeout
        self._session = requests.Session()
        self._close_lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        """幂等释放当前客户端拥有的 requests 连接池。"""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._session.close()

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.api_key:
            # qBittorrent 5.x API Key 用 Bearer 认证（实测 X-API-Key 返回 403）
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def login(self) -> bool:
        """用户名密码登录。使用 API Key 时可跳过。"""
        if self.api_key:
            return True
        try:
            resp = self._session.post(
                f"{self.url}/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
                timeout=self.timeout,
            )
            ok = resp.text.strip() == "Ok."
            if ok:
                logger.info("qBittorrent 登录成功")
            else:
                logger.error("qBittorrent 登录失败: 鉴权未通过")
            return ok
        except requests.RequestException as exc:
            logger.error("qBittorrent 登录异常: type=%s", type(exc).__name__)
            return False

    def _get(self, path: str, params: Optional[dict] = None):
        resp = self._session.get(
            f"{self.url}/api/v2{path}",
            headers=self._headers(),
            params=params,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp

    def _post(self, path: str, data: Optional[dict] = None):
        if not self.api_key:
            self.login()
        return self._post_authenticated(path, data)

    def _post_authenticated(self, path: str, data: dict | None = None):
        resp = self._session.post(
            f"{self.url}/api/v2{path}",
            headers=self._headers(),
            data=data or {},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp

    def add_torrent_detailed(self, urls: str = "", save_path: str = "",
                             category: str = "",
                             torrents: Optional[bytes] = None, *,
                             track_submission: bool = False,
                             can_proceed: Callable[[], bool] | None = None) -> TorrentAddResult:
        """添加下载任务并返回稳定、无敏感信息的失败分类。"""
        if not self.api_key:
            login_result = self._login_for_add()
            if not login_result.ok:
                return login_result
        data = {"urls": urls}
        if save_path:
            data["savepath"] = save_path
        if category:
            data["category"] = category
        files = {
            "torrents": ("upload.torrent", torrents, "application/x-bittorrent")
        } if torrents else None
        if can_proceed is not None and not can_proceed():
            return TorrentAddResult(False)
        tag = _QB_DOWNLOAD_TAG_PREFIX + uuid4().hex if track_submission else ""
        if tag:
            data["tags"] = tag
        result = self._send_torrent_add(data, files)
        if tag and (result.ok or result.failure_code == "qb_outcome_unknown"):
            return replace(result, submission_tag=tag)
        return result

    def _send_torrent_add(self, data: dict, files: dict | None = None) -> TorrentAddResult:
        try:
            resp = self._session.post(
                f"{self.url}/api/v2/torrents/add",
                headers=self._headers(),
                data=data,
                files=files,
                timeout=self.timeout,
            )
        except requests.ConnectTimeout:
            logger.warning("qB 添加任务失败: 建立连接超时")
            return TorrentAddResult(False, "qb_unavailable", True)
        except requests.ConnectionError as exc:
            reason = exc.args[0] if exc.args else None
            if isinstance(reason, MaxRetryError) and isinstance(reason.reason, NewConnectionError):
                logger.warning("qB 添加任务失败: 连接尚未建立")
                return TorrentAddResult(False, "qb_unavailable", True)
            logger.warning("qB 添加任务结果未知: 连接中断")
            return TorrentAddResult(False, "qb_outcome_unknown", False)
        except (requests.ReadTimeout, requests.Timeout):
            logger.warning("qB 添加任务结果未知: 请求超时")
            return TorrentAddResult(False, "qb_outcome_unknown", False)
        except requests.RequestException:
            logger.warning("qB 添加任务结果未知: 请求异常")
            return TorrentAddResult(False, "qb_outcome_unknown", False)

        status = (resp.status_code or 0)
        if status in (401, 403):
            logger.warning("qB 添加任务失败: 鉴权失败")
            return TorrentAddResult(False, "qb_auth_failed", False)
        if status == 429:
            logger.warning("qB 添加任务失败: 请求受限")
            return TorrentAddResult(False, "qb_rate_limited", True)
        if status >= 500:
            logger.warning("qB 添加任务结果未知: 服务端异常 status=%s", status)
            return TorrentAddResult(False, "qb_outcome_unknown", False)
        if status not in (200, 202):
            logger.warning("qB 添加任务失败: 请求被拒绝 status=%s", status)
            return TorrentAddResult(False, "qb_rejected", False)
        result = self._add_response(resp)
        if result.ok:
            logger.info("qB 添加任务成功")
        else:
            logger.warning("qB 添加任务未确认成功: status=%s code=%s", status, result.failure_code)
        return result

    def add_selected_magnet_detailed(
        self, url: str, *, infohash: str, selection: QBFileSelection,
        save_path: str = "", category: str = "", can_proceed: Callable[[], bool] | None = None,
    ) -> TorrentAddResult:
        """先获取纯元数据，再创建已停止且全部排除的任务，复验选集后才启动。"""
        if (not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", infohash)
                or not url.lower().startswith("magnet:?") or any(c in url for c in "\r\n\x00")):
            return TorrentAddResult(False, "qb_selection_source_invalid")
        if not self.api_key:
            login_result = self._login_for_add()
            if not login_result.ok:
                return login_result

        try:
            version = self._get("/app/webapiVersion").text.strip()
            if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                    or tuple(map(int, version.split("."))) < _QB_SELECTION_API_VERSION):
                return TorrentAddResult(False, "qb_selection_unsupported")
            if self._get_list("/torrents/info", params={"hashes": infohash[:40]}):
                return TorrentAddResult(False, "qb_selection_existing")
            metadata = self._wait_selection_metadata(url, can_proceed)
            if metadata is None:
                return TorrentAddResult(False, "qb_selection_metadata_unavailable", retryable=True)
            task_id, identities, count = self._check_selection_metadata(metadata, infohash, selection)
            preferences = self._get("/app/preferences").json()
            if not isinstance(preferences, dict) or preferences.get("merge_trackers") is not False:
                return TorrentAddResult(False, "qb_selection_merge_trackers")
            if self._get_list("/torrents/info", params={"hashes": "|".join(sorted(identities))}):
                return TorrentAddResult(False, "qb_selection_existing")
        except (requests.RequestException, ValueError):
            return TorrentAddResult(False, "qb_selection_manifest_unverified")

        tag = f"mediaflux-selection-{uuid4().hex}"
        if can_proceed is not None and not can_proceed():
            return TorrentAddResult(False)
        data = {
            "urls": url, "stopped": "true", "stopCondition": "MetadataReceived", "tags": tag,
            "filePriorities": ",".join(["0"] * count), "contentLayout": "Original",
        }
        if save_path:
            data["savepath"] = save_path
        if category:
            data["category"] = category
        result = self._send_torrent_add(data)
        if not result.ok and result.failure_code != "qb_outcome_unknown":
            return result

        try:
            task = self._wait_selection_torrent(task_id, tag)
            if task is None:
                return TorrentAddResult(False, _QB_SELECTION_UNKNOWN)
            if not self._owns_selection_torrent(task, task_id, tag):
                return TorrentAddResult(False, _QB_SELECTION_UNKNOWN)
            if not result.ok or (result.task_ids and result.task_ids != (task_id,)):
                raise ValueError("qB 未确认新增选集任务")
            files, priorities = self._stopped_selection_files(task, count)
            selected = selection.indexes(files)
            if any(priorities.values()):
                raise ValueError("qB 未保持初始排除优先级")
            if can_proceed is not None and not can_proceed():
                raise ValueError("qB 选集已取消")
            self._post_authenticated("/torrents/filePrio", {
                "hash": task_id, "id": "|".join(map(str, sorted(selected))), "priority": 1,
            })
            observed = self._selection_torrent(task_id)
            if observed is None or not self._owns_selection_torrent(observed, task_id, tag):
                raise ValueError("qB 选集任务归属已变化")
            final_files, final_priorities = self._stopped_selection_files(observed, count)
            if files != final_files or final_priorities != {index: int(index in selected) for index in files}:
                raise ValueError("qB 选集优先级复验失败")
            if can_proceed is not None and not can_proceed():
                raise ValueError("qB 选集已取消")
        except (requests.RequestException, ValueError):
            if self._discard_selection_torrent(task_id, tag):
                return TorrentAddResult(False, "qb_selection_verification_failed")
            return TorrentAddResult(False, _QB_SELECTION_UNKNOWN)

        try:
            self._post_authenticated("/torrents/start", {"hashes": task_id})
        except requests.RequestException:
            # 启动回执丢失时任务可能已在按选集下载，保留交由人工核对。
            return TorrentAddResult(False, _QB_SELECTION_UNKNOWN, task_ids=(task_id,))
        # 复用启动前最后一次归属核对，不等完成轮询后再认领同哈希任务。
        snapshot = TorrentTask.from_info(observed) if observed.get("name") else None
        return TorrentAddResult(True, task_ids=(task_id,), observed=snapshot)

    def _wait_selection_metadata(self, url: str, can_proceed: Callable[[], bool] | None) -> dict | None:
        deadline = time.monotonic() + _QB_METADATA_WAIT_SECONDS
        while can_proceed is None or can_proceed():
            response = self._post_authenticated("/torrents/fetchMetadata", {"source": quote(url, safe="")})
            if response.status_code == 200:
                metadata = response.json()
                if not isinstance(metadata, dict):
                    raise ValueError("qB 元数据响应格式无效")
                return metadata
            if response.status_code != 202:
                raise ValueError("qB 元数据响应状态无效")
            if time.monotonic() >= deadline:
                break
            time.sleep(_QB_SELECTION_POLL_SECONDS)
        return None

    @staticmethod
    def _check_selection_metadata(metadata: dict, infohash: str, selection: QBFileSelection) -> tuple[str, set[str], int]:
        digests = {value for key in ("infohash_v1", "infohash_v2")
                   if isinstance(value := metadata.get(key), str)
                   and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value)}
        task_id = metadata.get("hash")
        identities = {value[:40] for value in digests}
        info = metadata.get("info")
        raw_files = info.get("files") if isinstance(info, dict) else None
        if (infohash not in digests or not isinstance(task_id, str) or task_id not in identities
                or not isinstance(raw_files, list)
                or not raw_files or any(not isinstance(file, dict) for file in raw_files)):
            raise ValueError("qB 元数据身份或清单无效")
        files = {index: (file.get("path"), file.get("length")) for index, file in enumerate(raw_files)}
        if any(not _valid_file_identity(file) for file in files.values()):
            raise ValueError("qB 元数据文件信息无效")
        selection.indexes(files)
        return task_id, identities, len(files)

    def _selection_torrent(self, task_id: str) -> dict | None:
        return self._torrent_info(task_id, include_files=True)

    def _torrent_info(self, task_id: str, *, include_files: bool = False) -> dict | None:
        params = {"hashes": task_id}
        if include_files:
            params["includeFiles"] = "true"
        rows = self._get_list("/torrents/info", params=params)
        if len(rows) > 1 or (rows and rows[0].get("hash") != task_id):
            raise ValueError("qB 任务身份响应无效")
        return rows[0] if rows else None

    def _wait_selection_torrent(self, task_id: str, tag: str) -> dict | None:
        deadline = time.monotonic() + _QB_VISIBILITY_WAIT_SECONDS
        while True:
            task = self._selection_torrent(task_id)
            if task is not None:
                state = str(task.get("state") or "").casefold()
                checking = state in {"checkingdl", "checkingup", "checkingresumedata"}
                if not checking or not self._owns_selection_torrent(task, task_id, tag):
                    return task
            if time.monotonic() >= deadline:
                return task
            time.sleep(_QB_SELECTION_POLL_SECONDS)

    @staticmethod
    def _owns_selection_torrent(task: dict, task_id: str, tag: str) -> bool:
        tags = task.get("tags")
        return (task.get("hash") == task_id and isinstance(tags, str)
                and tag in {value.strip() for value in tags.split(",")})

    @staticmethod
    def _stopped_selection_files(task: dict, count: int) -> tuple[dict[int, tuple[str, int]], dict[int, int]]:
        raw_files = task.get("files")
        downloaded = task.get("downloaded")
        if (str(task.get("state") or "").casefold() not in _QB_STOPPED_STATES
                or type(downloaded) is not int or downloaded != 0
                or not isinstance(raw_files, list) or len(raw_files) != count
                or any(not isinstance(file, dict) for file in raw_files)):
            raise ValueError("qB 选集任务未停止或清单不完整")
        files: dict[int, tuple[str, int]] = {}
        priorities = {}
        for file in raw_files:
            index, path, size, priority = (file.get(key) for key in ("index", "name", "size", "priority"))
            identity = (path, size)
            if (type(index) is not int or index < 0 or index in files or not _valid_file_identity(identity)
                    or type(priority) is not int or priority not in {0, 1, 6, 7}):
                raise ValueError("qB 文件身份或优先级无效")
            files[index] = identity
            priorities[index] = priority
        return files, priorities

    def _discard_selection_torrent(self, task_id: str, tag: str) -> bool:
        try:
            task = self._selection_torrent(task_id)
            if task is None or not self._owns_selection_torrent(task, task_id, tag):
                return False
            self._post_authenticated("/torrents/delete", {"hashes": task_id, "deleteFiles": "false"})
            return self._selection_torrent(task_id) is None
        except (requests.RequestException, ValueError):
            return False

    def _login_for_add(self) -> TorrentAddResult:
        """为添加任务登录，并保留可安全重试所需的最小分类。"""
        try:
            resp = self._session.post(
                f"{self.url}/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
                timeout=self.timeout,
            )
        except (requests.ConnectTimeout, requests.ConnectionError):
            logger.warning("qB 登录失败: 下载器不可用")
            return TorrentAddResult(False, "qb_unavailable", True)
        except (requests.ReadTimeout, requests.Timeout):
            # 登录请求本身不创建下载任务；超时可安全重试。
            logger.warning("qB 登录失败: 下载器响应超时")
            return TorrentAddResult(False, "qb_unavailable", True)
        except requests.RequestException:
            logger.warning("qB 登录结果未知: 请求异常")
            return TorrentAddResult(False, "qb_outcome_unknown", False)

        status = (resp.status_code or 0)
        if status == 429:
            return TorrentAddResult(False, "qb_rate_limited", True)
        if status >= 500:
            return TorrentAddResult(False, "qb_server_error", True)
        if status in (401, 403) or (resp.text or "").strip() != "Ok.":
            logger.warning("qB 登录失败: 鉴权失败")
            return TorrentAddResult(False, "qb_auth_failed", False)
        return TorrentAddResult(True)

    @staticmethod
    def _add_response(resp) -> TorrentAddResult:
        """一次解析添加回执；明确拒绝与无法确认的结果分别交给既有恢复链。"""
        text = (resp.text or "").strip().lower()
        if text in ("ok.", "ok", "true", ""):
            return TorrentAddResult(True)
        if text == "fails.":
            return TorrentAddResult(False, "qb_rejected")
        unknown = TorrentAddResult(False, "qb_outcome_unknown")
        try:
            data = resp.json()
        except (ValueError, AttributeError):
            return unknown
        if not isinstance(data, dict):
            return unknown
        counts = tuple(data.get(key, 0) for key in ("success_count", "pending_count", "failure_count"))
        if any(type(value) is not int or value < 0 for value in counts):
            return unknown
        ids = data.get("added_torrent_ids", [])
        task_ids = tuple(dict.fromkeys(
            normalized for value in (ids if isinstance(ids, list) else [])
            if re.fullmatch(r"[0-9a-f]{40}", normalized := str(value or "").strip().lower())
        ))
        accepted = bool(counts[0] or counts[1] or task_ids)
        if counts[2]:
            return TorrentAddResult(False, "qb_outcome_unknown" if accepted else "qb_rejected", task_ids=task_ids)
        if accepted:
            return TorrentAddResult(True, task_ids=task_ids)
        return unknown

    def _get_list(self, path: str, params: Optional[dict] = None) -> list[dict]:
        """列表型读取共用响应合同；无效载荷不能伪装成真实的空结果。"""
        data = self._get(path, params=params).json()
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("qBittorrent 列表响应格式无效")
        return data

    def list_torrents(self, category: str = "") -> list[TorrentTask]:
        if not self.api_key:
            self.login()
        params = {}
        if category:
            params["category"] = category
        resp = self._get_list("/torrents/info", params=params)
        return [TorrentTask.from_info(t) for t in resp]

    def get_torrent(self, task_id: str) -> TorrentTask | None:
        if not self.api_key and not self.login():
            raise ValueError("qBittorrent 鉴权失败")
        info = self._torrent_info(task_id)
        return TorrentTask.from_info(info) if info is not None else None

    def get_torrent_files(self, torrent_hash: str) -> list[TorrentFile]:
        """读取 torrent 文件清单，供完成后的本地入库精确定位。"""
        if not self.api_key:
            self.login()
        data = self._get_list("/torrents/files", params={"hash": torrent_hash})
        return [
            TorrentFile(
                index=int(item.get("index", index)),
                name=str(item.get("name") or ""),
                size=int(item.get("size") or 0),
                progress=float(item.get("progress") or 0),
                priority=item.get("priority"),
            )
            for index, item in enumerate(data)
        ]

    def export_torrent(self, torrent_hash: str) -> bytes:
        """通过 qB 5.x Web API 导出现有任务的原始 ``.torrent`` 数据。"""
        normalized_hash = (torrent_hash or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", normalized_hash):
            raise QBTorrentExportError("invalid_hash")
        if not self.api_key and not self.login():
            raise QBTorrentExportError("authentication")
        headers = self._headers()
        headers["Accept"] = "application/x-bittorrent, application/octet-stream;q=0.9, */*;q=0.1"
        try:
            response = self._session.post(
                f"{self.url}/api/v2/torrents/export",
                headers=headers,
                data={"hash": normalized_hash},
                timeout=self.timeout,
            )
        except requests.Timeout as exc:
            raise QBTorrentExportError("timeout") from exc
        except requests.RequestException as exc:
            raise QBTorrentExportError("connection") from exc

        status = (response.status_code or 0)
        if status in {401, 403}:
            raise QBTorrentExportError("authentication")
        if status == 404:
            raise QBTorrentExportError("not_found")
        if status == 409:
            raise QBTorrentExportError("unavailable")
        if status == 429:
            raise QBTorrentExportError("rate_limited")
        if status >= 500:
            raise QBTorrentExportError("server_error")
        if status < 200 or status >= 300:
            raise QBTorrentExportError("invalid_response")
        payload = bytes(response.content or b"")
        if not payload:
            raise QBTorrentExportError("empty_response")
        if len(payload) > 10 * 1024 * 1024:
            raise QBTorrentExportError("too_large")
        return payload

    def get_transfer_info(self) -> TransferInfo:
        if not self.api_key:
            self.login()
        data = self._get("/transfer/info").json()
        if not isinstance(data, dict) or not isinstance(data.get("connection_status"), str):
            raise ValueError("qBittorrent 传输响应格式无效")
        return TransferInfo(
            connection_status=data["connection_status"],
            dl_info_speed=data.get("dl_info_speed", 0),
            dl_info_data=data.get("dl_info_data", 0),
            up_info_speed=data.get("up_info_speed", 0),
            up_info_data=data.get("up_info_data", 0),
            dl_rate_limit=data.get("dl_rate_limit", 0),
            up_rate_limit=data.get("up_rate_limit", 0),
            dht_nodes=data.get("dht_nodes", 0),
        )

    @staticmethod
    def _connection_test_response(response: requests.Response) -> str:
        status = (response.status_code or 0)
        if status in {401, 403}:
            raise QBConnectionTestError("authentication")
        if status == 404:
            raise QBConnectionTestError("not_qb_api")
        if status == 429:
            raise QBConnectionTestError("rate_limited")
        if status >= 500:
            raise QBConnectionTestError("server_error")
        if 300 <= status < 400:
            raise QBConnectionTestError("redirect")
        if status < 200 or status >= 300:
            raise QBConnectionTestError("invalid_response")
        value = response.text.strip()
        if not value or len(value) > 100:
            raise QBConnectionTestError("invalid_response")
        return value

    def test_connection(self) -> dict[str, str]:
        """验证网络、认证和 qB Web API，仅执行只读版本请求。"""
        try:
            auth_mode = "api_key" if self.api_key else "password"
            if not self.api_key:
                login_response = self._session.post(
                    f"{self.url}/api/v2/auth/login",
                    data={"username": self.username, "password": self.password},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                if (login_response.status_code or 0) in {401, 403}:
                    raise QBConnectionTestError("authentication")
                if (login_response.status_code or 0) == 404:
                    raise QBConnectionTestError("not_qb_api")
                if (login_response.status_code or 0) == 429:
                    raise QBConnectionTestError("rate_limited")
                if (login_response.status_code or 0) >= 500:
                    raise QBConnectionTestError("server_error")
                if login_response.text.strip() != "Ok.":
                    raise QBConnectionTestError("authentication")
            versions: dict[str, str] = {}
            for key, path in (("app", "/app/version"), ("webapi", "/app/webapiVersion")):
                response = self._session.get(
                    f"{self.url}/api/v2{path}",
                    headers=self._headers(),
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                versions[key] = self._connection_test_response(response)
            versions["auth_mode"] = auth_mode
            return versions
        except QBConnectionTestError:
            raise
        except requests.Timeout as exc:
            raise QBConnectionTestError("timeout") from exc
        except requests.ConnectionError as exc:
            raise QBConnectionTestError("connection") from exc
        except requests.RequestException as exc:
            raise QBConnectionTestError("connection") from exc

    def get_version(self) -> dict[str, str]:
        return {
            "app": self._get("/app/version").text.strip(),
            "webapi": self._get("/app/webapiVersion").text.strip(),
        }

    def pause_torrents(self, hashes: str) -> bool:
        """暂停/停止任务，优先 qB 5.x stop，回退 4.x pause。"""
        return self._post_with_fallback("/torrents/stop", "/torrents/pause", hashes)

    def resume_torrents(self, hashes: str) -> bool:
        """恢复/开始任务，优先 qB 5.x start，回退 4.x resume。"""
        return self._post_with_fallback("/torrents/start", "/torrents/resume", hashes)

    def delete_torrents(self, hashes: str, delete_files: bool = False) -> bool:
        self._post("/torrents/delete", {
            "hashes": hashes,
            "deleteFiles": "true" if delete_files else "false",
        })
        return True

    def _post_with_fallback(self, primary: str, legacy: str, hashes: str) -> bool:
        try:
            self._post(primary, {"hashes": hashes})
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status not in (404, 405):
                raise
            self._post(legacy, {"hashes": hashes})
        return True
