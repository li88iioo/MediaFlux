"""光鸭下载落稳观察与 Writer 交接的成员证据。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from app.clients.guangya import GuangYaClient, GuangYaFile
from app.config import get

STAGING_SETTLE_MAX_ATTEMPTS = 8


@dataclass(frozen=True)
class SettledDownloadSource:
    request_id: int
    directory_id: str
    parent_id: str
    name: str
    digest: str

    @classmethod
    def from_request(cls, row) -> SettledDownloadSource:
        return cls(int(row["id"]), row["gy_target_dir"] or "", row["gy_staging_parent_dir"] or "",
                   row["gy_staging_name"] or "", row["gy_settle_snapshot"] or "")

    @property
    def binding(self) -> tuple[str, str, str, str]:
        return self.directory_id, self.parent_id, self.name, self.digest


def staging_member(directory_id: str, item: GuangYaFile) -> tuple:
    return directory_id, item.file_id, item.name, item.is_dir, item.size, item.etag, item.updated_at


def read_staging_snapshot(
    client: GuangYaClient, root_id: str, children: list[GuangYaFile] | None = None,
) -> tuple[int, str, dict[str, tuple]]:
    max_entries = max(100, int(get("DOWNLOAD_GY_SETTLE_MAX_ENTRIES", "20000") or 20000))
    stack = [root_id]
    members: dict[str, tuple] = {}
    count = 0
    while stack:
        directory_id = stack.pop()
        entries = children if directory_id == root_id and children is not None else client.list_dir(directory_id)
        for item in entries:
            if len(members) >= max_entries:
                raise RuntimeError("隔离目录项目超过落稳检查上限")
            if not item.file_id or item.file_id == root_id or item.file_id in members:
                raise RuntimeError("隔离目录成员身份缺失或重复，无法核实")
            members[item.file_id] = staging_member(directory_id, item)
            if item.is_dir:
                stack.append(item.file_id)
            else:
                count += 1
    digest = hashlib.sha256(json.dumps(sorted(members.values())).encode()).hexdigest() if count else ""
    return count, digest, members


def staging_settle_delay(attempt: int) -> int:
    delays = (30, 30, 30, 60, 120, 300, 600, 900)
    return delays[min(max(1, attempt) - 1, len(delays) - 1)]
