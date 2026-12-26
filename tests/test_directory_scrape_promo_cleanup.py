"""手动目录刮削的推广识别、授权和写入边界。"""

import hashlib
from dataclasses import replace
from typing import cast

import pytest

from app import database as db
from app.clients.guangya import GuangYaClient
from app.modules.directory_scrape import (
    DirectoryScrapeService,
    DirectoryScrapeStore,
    _restore_directory_scrape_preview,
)
from app.modules.directory_scrape_errors import (
    DirectoryScrapeConflictError,
    DirectoryScrapeRequestError,
)
from app.modules.organize import OrganizeRules
from app.modules.scraper import TMDBScraper
from app.repositories import download_requests
from tests.support import _DirectoryScrapeTMDB, isolated_test_database
from tests.test_guangya_directory_scrape import _dir, _file, _MutableTreeClient


@pytest.fixture
def scrape(monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("目录刮削用例禁止连接外部服务")

    monkeypatch.setattr("socket.socket.connect", deny_network)
    monkeypatch.setattr("socket.socket.connect_ex", deny_network)
    gcid, clip_size = "A" * 40, 15_089_802
    from app.modules.organize_scan import _RELEASE_PROMO_SIGNATURES

    monkeypatch.setitem(_RELEASE_PROMO_SIGNATURES, "mp4", {
        hashlib.sha256(f"{gcid}:{clip_size}".encode()).hexdigest(),
    })
    marker = "【更多无水印高品质资源请访问 www.example.com】"
    source_files = [
        _file("movie", "Iron.Man.2008.1080p.mkv", "source"),
        _file("subtitle", "Iron.Man.2008.1080p.zh.srt", "source", size=2048),
        _file("marker", f"{marker}.mkv", "source", size=60_000),
        _file("document", f"{marker}.doc", "source", size=40_000),
        _file("clip", "发行附件.MP4", "source", size=clip_size, etag=gcid.lower()),
    ]
    source, archive = _dir("source", "Iron Man"), _dir("archive", "媒体库")
    cloud = _MutableTreeClient(
        {"0": [source, archive], "source": source_files, "archive": []},
        {entry.file_id: entry for entry in [source, archive, *source_files]},
    )
    rules = OrganizeRules(
        target_dir_id="archive", small_file_mb=0, clean_empty=True, link_strm=False,
        notify_enabled=False, region_split=False, year_split=False,
    )
    with isolated_test_database():
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, cloud), scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
            store=DirectoryScrapeStore(), rules_loader=lambda: rules,
        )
        try:
            yield service, cloud
        finally:
            service.close()


def _preview(service, *, scope="directory"):
    inspection = (service.inspect_file("owner", "movie") if scope == "file"
                  else service.inspect("owner", "source"))
    return service.preview("owner", inspection["inspection_id"], "1726", "movie")


def _replace_marker(cloud):
    old = cloud.infos["marker"]
    marker = replace(old, etag="new-marker-version")
    cloud.tree[old.parent_id] = [marker if item.file_id == marker.file_id else item
                                 for item in cloud.tree[old.parent_id]]
    cloud.infos[marker.file_id] = marker


@pytest.mark.parametrize("layout", ["direct", "nested", "permanent-root"])
def test_directory_scrape_excludes_promotion_from_plans_and_recycles_after_archive(scrape, monkeypatch, layout):
    service, cloud = scrape
    parent = "source"
    if layout != "direct":
        members = [item.file_id for item in cloud.list_dir(parent)]
        parent = cloud.create_dir("Iron Man 2008", "source")
        cloud.move(members, parent)
    if layout == "permanent-root":
        monkeypatch.setenv("GY_ORGANIZE_SOURCE_DIRS", '[{"id":"source","name":"永久来源"}]')

    inspected = service.inspect("owner", "source")
    assert inspected["counts"] == {"video": 1, "subtitle": 1, "metadata": 0}
    assert inspected["pending_videos"] == []
    preview = service.preview("owner", inspected["inspection_id"], "1726", "movie")
    assert [plan["file_id"] for plan in preview["plans"]] == ["movie"]
    assert [plan["file_id"] for plan in preview["companion_plans"]] == ["subtitle"]
    assert cloud.deleted == [] and cloud.infos["movie"].parent_id == parent

    result = service.execute_preview("owner", preview["preview_id"])

    assert result["stats"]["moved"] == result["stats"]["subtitle_moved"] == 1
    assert result["stats"]["promo_files_recycled"] == 3
    assert cloud.infos["movie"].parent_id == cloud.infos["subtitle"].parent_id != parent
    assert parent in cloud.deleted
    assert ("source" in cloud.infos) == (layout == "permanent-root")
    promo_audits = [row for row in db.list_organize_delete_audits() if row["trigger"] == "organize_release_promo_cleanup"]
    assert {(row["file_id"], row["parent_id"], row["status"]) for row in promo_audits} == {
        (file_id, parent, "success") for file_id in ("marker", "document", "clip")
    }


@pytest.mark.parametrize("receipt", ["wrong-parent", "wrong-source"])
def test_directory_scrape_requires_settled_video_from_the_same_parent_and_source(scrape, receipt):
    service, cloud = scrape
    unrelated = cloud.create_dir("同批中的另一发行目录", "source")
    cloud.move(["clip"], unrelated)
    db.add_organize_log(
        "guangya", "/old/movie.mkv", "/archive/movie.mkv", "historical", "success", "1726",
        source_dir_id="outside" if receipt == "wrong-source" else "source",
        original_parent_id=unrelated if receipt == "wrong-source" else "another-parent",
        current_parent_id="archive", target_parent_id="archive",
    )

    result = service.execute_preview("owner", _preview(service)["preview_id"])

    assert result["stats"]["moved"] == 1
    assert cloud.infos["clip"].parent_id == unrelated
    assert set(cloud.deleted).isdisjoint({"clip", unrelated})
    assert any("缺少正片入库或同版本回收记录" in reason
               for reason in result["stats"]["empty_dir_cleanup_reasons"])


def test_single_file_scrape_does_not_authorize_sibling_promotion_cleanup(scrape):
    service, cloud = scrape
    preview = _preview(service, scope="file")

    result = service.execute_preview("owner", preview["preview_id"])

    assert result["stats"]["moved"] == 1
    assert {item.file_id for item in cloud.list_dir("source")} == {"marker", "document", "clip"}
    assert cloud.deleted == [] and db.list_organize_delete_audits() == []


@pytest.mark.parametrize("stage", ["preview", "execute", "durable"])
def test_directory_scrape_rejects_promotion_version_drift_before_writes(scrape, stage):
    service, cloud = scrape
    if stage == "durable":
        payload = service.build_execution("owner", "source", "movie", tmdb_id="1726")["execution_payload"]
        _replace_marker(cloud)
        with pytest.raises(DirectoryScrapeConflictError, match="刮削预览已变化"):
            _restore_directory_scrape_preview(service, payload)
    else:
        inspection_id = service.inspect("owner", "source")["inspection_id"]
        preview = service.preview("owner", inspection_id, "1726", "movie") if stage == "execute" else None
        _replace_marker(cloud)
        with pytest.raises(DirectoryScrapeConflictError, match="目录内容已变化"):
            if preview is None:
                service.preview("owner", inspection_id, "1726", "movie")
            else:
                service.execute_preview("owner", preview["preview_id"])
    assert cloud.infos["movie"].parent_id == "source"
    assert cloud.deleted == [] and db.list_organize_delete_audits() == []


@pytest.mark.parametrize("change", ["new-item", "new-version"])
def test_directory_scrape_preserves_promotions_changed_after_archive(scrape, monkeypatch, change):
    service, cloud = scrape
    preview = _preview(service)
    move = cloud.move

    def move_and_change_promotion(file_ids, target_id):
        moved = move(file_ids, target_id)
        if "movie" in file_ids:
            if change == "new-version":
                _replace_marker(cloud)
            else:
                late = replace(cloud.infos["clip"], file_id="late", name="新上传发行附件.mp4")
                cloud.tree["source"].append(late)
                cloud.infos[late.file_id] = late
        return moved

    monkeypatch.setattr(cloud, "move", move_and_change_promotion)

    result = service.execute_preview("owner", preview["preview_id"])

    assert result["stats"]["moved"] == 1
    assert ("late" in cloud.infos if change == "new-item" else cloud.infos["marker"].etag == "new-marker-version")
    assert cloud.deleted == [] and db.list_organize_delete_audits() == []


@pytest.mark.parametrize("active", [True, False], ids=["downloading", "retained"])
def test_directory_scrape_leaves_promotion_inside_download_isolation(scrape, active):
    service, cloud = scrape
    cloud.rename("source", "MF-42-Iron Man")
    members = [item.file_id for item in cloud.list_dir("source")]
    parent = cloud.create_dir("Iron Man 2008", "source")
    cloud.move(members, parent)
    request_id, _ = download_requests.create_download_request("directory-promo-staging", "magnet")
    download_requests.update_download_request(
        request_id, targets="guangya", status="downloading" if active else "completed",
        gy_status="downloading" if active else "completed", gy_isolated=1,
        gy_target_dir="source", gy_staging_parent_dir="0", gy_staging_name="MF-42-Iron Man",
        gy_staging_cleanup_status="pending" if active else "retained",
        organize_started=0 if active else 1, organize_status="queued" if active else "completed",
        gy_task_id="fixture-task", gy_task_ids='["fixture-task"]',
    )
    preview = _preview(service)

    if active:
        with pytest.raises(DirectoryScrapeConflictError, match="下载目录仍在写入或整理中"):
            service.execute_preview("owner", preview["preview_id"])
        assert cloud.infos["movie"].parent_id == parent
    else:
        assert service.execute_preview("owner", preview["preview_id"])["stats"]["moved"] == 1
    assert set(cloud.deleted).isdisjoint({"clip", "document", "marker", "source", parent})
    assert {"clip", "document", "marker"} <= {item.file_id for item in cloud.list_dir(parent)}


@pytest.mark.parametrize("reason", ["clean-empty-disabled", "different-content"])
def test_directory_scrape_keeps_unclassified_video_in_media_checks(scrape, monkeypatch, reason):
    service, cloud = scrape
    if reason == "clean-empty-disabled":
        rules = replace(service.rules_loader(), clean_empty=False)
        monkeypatch.setattr(service, "rules_loader", lambda: rules)
    else:
        other = replace(cloud.infos["clip"], file_id="other", etag="B" * 40)
        cloud.tree["source"].append(other)
        cloud.infos[other.file_id] = other

    with pytest.raises(DirectoryScrapeRequestError, match="多个不同媒体"):
        service.inspect("owner", "source")
    assert cloud.deleted == []
