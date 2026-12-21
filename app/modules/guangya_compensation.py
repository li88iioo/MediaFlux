"""光鸭移动/改名的共同补偿边界：响应异常不等于服务端没有提交。"""

from __future__ import annotations

import time
from collections.abc import Sequence

from app.clients.guangya import GuangYaFile


class GuangYaCompensationError(RuntimeError):
    """恢复无法确认；调用方必须持久化人工核验状态，不能宣称已回滚。"""

    def __init__(self, message: str, snapshot: GuangYaFile | None = None):
        super().__init__(message)
        self.snapshot = snapshot


def restore_guangya_file(
    client, expected: GuangYaFile, *, operation_locations: Sequence[tuple[str, str]]
) -> GuangYaFile:
    """根据实际对象状态恢复名字/父目录，并复核最终状态；不删除任何对象。

    不采信调用者在异常前留下的 current 变量。状态不可读时拒绝盲写；
    补偿本身超时也保留失败语义，交由现有日志/任务表达人工核验。
    """

    def read() -> GuangYaFile:
        try:
            remote = client.file_info(expected.file_id)
        except Exception as exc:
            raise GuangYaCompensationError("补偿状态不可读取，必须人工核验") from exc
        if (
            not isinstance(remote, GuangYaFile)
            or remote.is_dir
            or remote.file_id != expected.file_id
        ):
            raise GuangYaCompensationError("补偿对象身份不可确认，必须人工核验")
        if (expected.size and remote.size != expected.size) or (
            expected.etag and remote.etag != expected.etag
        ):
            raise GuangYaCompensationError(
                "补偿对象内容身份已变化，必须人工核验", remote
            )
        return remote

    if not expected.file_id or not expected.name or not expected.parent_id:
        raise GuangYaCompensationError("补偿目标快照不完整，必须人工核验")
    remote = read()
    original = (expected.parent_id, expected.name)
    if (remote.parent_id, remote.name) == original:
        return remote
    if (remote.parent_id, remote.name) not in operation_locations:
        raise GuangYaCompensationError(
            "补偿时无法确认文件位置和名称仍属于原操作，已保留云端现状，请人工核验", remote
        )
    try:
        if remote.name != expected.name:
            if client.rename(expected.file_id, expected.name) is False:
                raise RuntimeError("provider returned false")
            if remote.parent_id != expected.parent_id:
                # 两次请求之间也可能被接管。允许改名尚未可见，但不能移动其他位置的文件。
                latest = read()
                if (latest.parent_id, latest.name) == original:
                    return latest
                if latest.parent_id != remote.parent_id or latest.name not in (remote.name, expected.name):
                    raise GuangYaCompensationError("补偿期间文件位置已变化，必须人工核验", latest)
        if remote.parent_id != expected.parent_id and client.move([expected.file_id], expected.parent_id) is False:
            raise RuntimeError("provider returned false")
    except GuangYaCompensationError:
        raise
    except Exception as exc:
        try:
            latest = read()
        except GuangYaCompensationError:
            latest = None
        raise GuangYaCompensationError(
            "云端补偿请求失败，必须人工核验", latest
        ) from exc
    # 写 ACK 不代表详情立即可见；只等待同一对象状态收敛，绝不重发写操作。
    for delay in (0, 0.25, 0.5, 1, 2):
        if delay:
            time.sleep(delay)
        verified = read()
        if verified.name == expected.name and verified.parent_id == expected.parent_id:
            return verified
    raise GuangYaCompensationError("云端补偿结果不一致，必须人工核验", verified)
