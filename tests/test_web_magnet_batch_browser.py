"""批量磁力的 Chromium 行为与真实 Web API 回放，所有服务使用离线夹具。"""
from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.indexers import downloads
from app.main import create_app
from app.modules.download_dispatcher import create_request
from app.repositories import download_requests
from tests import test_agent_kernel_browser as harness
from tests.test_agent_guangya_offline_effects import cloud_backend as cloud_backend
from tests.test_config_empty_values_api import login
from tests.test_magnet_batch import archive_batch as archive_batch
from tests.test_magnet_batch import count, link as archive_link

API = "/api/downloads/magnets/"


def link(index: int, title: str = "") -> str:
    url = f"magnet:?xt=urn:btih:{index:040x}&tr=https://tracker.invalid/fixture-passkey"
    return url + ("&dn=" + quote(title) if title else "")


@pytest.fixture(scope="module")
def browser():
    if harness.sync_playwright is None:
        pytest.skip("需要 Playwright 执行 Chromium 离线回放")
    with harness.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=harness._chromium_executable(playwright),
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking"],
        )
        yield browser
        browser.close()


@pytest.fixture
def pages(browser, cloud_backend):
    with TestClient(create_app()) as client:
        login(client)
        opened, errors, unexpected = [], [], []

        def open_page(path: str, width: int, intercept=None):
            page = browser.new_page(viewport={"width": width, "height": 844})
            opened.append(page)
            posted = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route_web_socket("**/*", lambda websocket: websocket.close())

            def handle(route):
                request = route.request
                url = urlsplit(request.url)
                if url.netloc != "testserver":
                    route.abort()
                    return
                if request.method == "POST":
                    posted.append(url.path)
                if intercept and intercept(route, url.path):
                    return
                if request.method != "GET" and not (
                    url.path.startswith(API) or url.path == "/api/downloads/direct/preview"
                ):
                    unexpected.append(url.path)
                    route.abort()
                    return
                headers = {key: value for key, value in request.headers.items()
                           if key in {"x-csrf-token", "content-type", "origin", "referer"}}
                target = url.path + ("?" + url.query if url.query else "")
                response = client.request(request.method, target, headers=headers, content=request.post_data_buffer)
                route.fulfill(status=response.status_code, body=response.content, headers={
                    "content-type": response.headers.get("content-type", "text/plain"),
                })

            page.route("**/*", handle)
            page.goto("http://testserver" + path)
            if path == "/agent":
                page.wait_for_function("!document.getElementById('agentAttach').disabled")
            return page, posted

        yield open_page
        for page in opened:
            page.close()
        assert not unexpected
        assert not errors


def paste(page, text: str) -> None:
    page.locator("#agentPrompt").evaluate("""(input, text) => {
        const data = new DataTransfer();
        data.setData('text/plain', text);
        input.dispatchEvent(new ClipboardEvent('paste', {
            bubbles: true, cancelable: true, clipboardData: data,
        }));
    }""", text)


def screenshot(page, name: str) -> None:
    if folder := os.getenv("MEDIAFLUX_UI_SCREENSHOTS"):
        page.screenshot(path=str(Path(folder) / name))


@pytest.mark.parametrize("mode,width", [("agent", 390), ("downloads", 1366)])
def test_real_preview_and_once_only_submit(pages, cloud_backend, mode, width):
    from playwright.sync_api import expect

    text = []
    names = {}
    for episode in range(1, 13):
        title = f"离线样片.S01E{episode:02d}.1080p.WEB-DL"
        magnet = link(episode, title)
        text.append(magnet)
        names[magnet] = title + ".mkv"
        if episode <= 4:
            row = create_request(downloads.direct_url_input(magnet), "", "", origin="web")
            download_requests.update_download_request(row["id"], status="completed", gy_status="completed")

    def resolve(url):
        result = deepcopy(cloud_backend.manifest)
        result["data"]["subfiles"][0].update(name=names[url], path="/" + names[url])
        return result

    cloud_backend.transport.cloud_resolve_url.side_effect = resolve
    page, posted = pages("/" + mode, width)
    raw = "\n".join(text)
    if mode == "agent":
        paste(page, raw)
    else:
        page.get_by_role("button", name="添加下载").click()
        page.locator("[data-magnet-file]").set_input_files({
            "name": "fixture.txt", "mimeType": "text/plain", "buffer": raw.encode(),
        })
        expect(page.locator("#magnetBatchText")).to_have_value(raw)
        page.get_by_role("button", name="预览文件").click()

    rows = page.locator("[data-magnet-rows] > li")
    expect(rows).to_have_count(12)
    assert rows.evaluate_all("rows => rows.map(row => Number(row.dataset.magnetId))") == [
        *range(5, 13), *range(1, 5),
    ]
    expect(rows.last).to_contain_text("请求 #4 · 已下载")
    expect(page.locator("[data-magnet-status]")).to_have_text("已选 8 条 · 8 个文件")
    expect(page.locator("#magnetBatchTitle")).to_have_css("outline-style", "none")
    assert count() == 4 and not cloud_backend.creates
    assert posted == [API + "preview"]
    screenshot(page, f"magnet-{mode}-{width}.png")

    row = page.locator('[data-magnet-id="12"]')
    row.get_by_role("button", name=re.compile("选择文件")).click()
    row.get_by_role("checkbox", name=re.compile("readme.txt")).check()
    with page.expect_request("**/magnets/submit") as submission:
        page.get_by_role("button", name="确认下载").click()
    body = submission.value.post_data_json
    assert body["target"] == "guangya"
    assert body["items"] == [{"id": i, "file_indexes": [0, 3] if i == 12 else [0]} for i in range(5, 13)]
    expect(page.locator("[data-magnet-results] > li")).to_have_count(8)
    expect(page.locator("[data-magnet-status]")).to_contain_text("已提交 8 条")
    assert count() == 12 and len(cloud_backend.creates) == 8
    assert [call["fileIndexes"] for call in cloud_backend.creates] == [[0]] * 7 + [[0, 3]]
    assert posted == [API + "preview", API + "submit"]


def choices(*, qb_ready=True):
    return [
        {"target": "guangya", "label": "光鸭·按规则分流", "ready": True},
        {"target": "qb", "label": "qBittorrent", "ready": qb_ready},
        {"target": "both", "label": "光鸭 + qBittorrent", "ready": qb_ready},
        {"target": "guangya", "label": "光鸭·NSFW · 专用来源", "nsfw_source_id": "fixture", "ready": True},
    ]


def resource(index, **fields):
    return {
        "id": index, "title": "长标题 [网站广告] 样片 E01",
        "display_title": "样片", "episode_label": "S01E01", "version_label": "4K 高码 首选 · ColorWEB",
        "directory": "接收目录", "selected": False, "files": [
            {"index": 0, "name": "video.mkv", "size": 100, "selected": True, "locked": False},
            {"index": 2, "name": "locked.mp4", "size": 100, "selected": False, "locked": True, "exclude_reason": "广告"},
            {"index": 3, "name": "字幕.ass", "size": 50, "selected": False, "locked": False},
        ],
        **fields,
    }


def test_archive_exclusion_preserves_manual_choices_and_submits_remaining_files(pages, cloud_backend, archive_batch):
    from playwright.sync_api import expect

    page, posted = pages("/downloads", 390)
    page.get_by_role("button", name="添加下载").click()
    page.locator("#magnetBatchText").fill(archive_batch)
    page.get_by_role("button", name="预览文件").click()

    def row(number):
        return page.locator(f'[data-magnet-id="{number}"]')

    def picked(number):
        return row(number).locator(".magnet-batch-item-label input")

    def file(number, name):
        return row(number).get_by_role("checkbox", name=re.compile(name))

    expect(picked(1)).to_be_checked()
    row(2).get_by_role("button", name=re.compile("选择文件")).click()
    file(2, r"E113.*\.ass").check()
    expect(picked(2)).to_be_checked()
    expect(picked(1)).not_to_be_checked()
    picked(3).check()
    picked(4).uncheck()
    row(5).get_by_role("button", name=re.compile("选择文件")).click()
    file(5, r"E114.*\.ass").check()
    file(5, r"E115.*\.en\.ass").check()
    file(5, "补充.srt").check()
    row(6).get_by_role("button", name=re.compile("选择文件")).click()
    file(6, "E117").uncheck()
    expect(page.locator("[data-magnet-status]")).to_have_text("已选 4 条 · 9 个文件")

    exclude = page.get_by_role("button", name="排除已归档")
    exclude.click()
    exclude.click()
    assert [number for number in range(1, 7) if picked(number).is_checked()] == [2, 5]
    expect(file(2, r"E113.*\.ass")).to_be_checked()
    expect(row(5)).to_contain_text("部分视频已归档")
    expect(file(5, r"E114.*\.mkv.*已归档")).not_to_be_checked()
    expect(file(5, r"E114.*\.ass.*对应视频已归档")).not_to_be_checked()
    expect(file(5, r"E115.*\.mkv")).to_be_checked()
    expect(file(5, r"E115.*\.en\.ass.*该扩展名默认不选")).to_be_checked()
    expect(file(5, r"E115.*\.cht\.srt")).not_to_be_checked()
    expect(file(5, "补充.srt")).to_be_checked()
    expect(page.locator("[data-magnet-status]")).to_have_text("已选 2 条 · 5 个文件")
    assert page.locator(".magnet-batch-body").evaluate("body => body.scrollWidth <= body.clientWidth")
    assert posted == [API + "preview"] and count() == 0 and not cloud_backend.creates
    file(5, r"E114.*\.ass").scroll_into_view_if_needed()
    screenshot(page, "magnet-archive-exclusion-390.png")

    with page.expect_request("**/magnets/submit") as submission:
        page.get_by_role("button", name="确认下载").click()
    assert submission.value.post_data_json["items"] == [
        {"id": 2, "file_indexes": [0, 7]}, {"id": 5, "file_indexes": [1, 7, 12]},
    ]
    expect(page.locator("[data-magnet-status]")).to_contain_text("已提交 2 条")
    assert [(call["url"], call["fileIndexes"]) for call in cloud_backend.creates] == [
        (archive_link(2), [0, 7]), (archive_link(5), [1, 7, 12]),
    ]
    assert posted == [API + "preview", API + "submit"] and count() == 2


def test_selection_versions_routing_and_mobile_footer(pages):
    from playwright.sync_api import expect

    bodies = []

    def serve(route, path):
        if path == API + "submit":
            body = route.request.post_data_json
            bodies.append(body)
            items = [{"id": item["id"], "status": "duplicate", "retryable": False} for item in body["items"]]
            route.fulfill(json={"total": len(items), "submitted": 0, "failed": 0, "skipped": len(items), "items": items})
            return True
        if path != API + "preview":
            return False
        route.fulfill(json={"token": "preview", "target": "guangya", "targets": choices(), "items": [
            resource(1, selected=True, group="same", recommended=True),
            resource(2, group="same", directory="其它", version_label="1080p · ZeroTV"),
            resource(3, in_library=True),
            resource(4, files=[], resolve_error="无法读取清单", selected=True),
            resource(5, disabled=True, request_id=77, reason="已下载", files=[]),
        ]})
        return True

    page, posted = pages("/downloads", 320, serve)
    page.get_by_role("button", name="添加下载").click()
    page.locator("#magnetBatchText").fill(link(1))
    page.get_by_role("button", name="预览文件").click()
    def row(index):
        return page.locator(f'[data-magnet-id="{index}"]')

    def picked(index):
        return row(index).locator(".magnet-batch-item-label input")

    expect(row(1)).to_contain_text("4K 高码 首选 · ColorWEB")
    expect(row(1)).not_to_contain_text("网站广告")
    expect(row(1).locator("strong")).to_have_attribute("title", re.compile("网站广告"))
    expect(row(1)).to_contain_text("目录 · 接收目录")
    expect(row(2)).to_contain_text("目录 · 其它")
    expect(row(5)).to_contain_text("请求 #77 · 已下载")
    assert page.locator(".magnet-batch-actions").evaluate("""row => {
        const tops = [...row.querySelectorAll(':scope > button:not([hidden])')].map(b => b.getBoundingClientRect().top);
        return Math.max(...tops) - Math.min(...tops);
    }""") <= 2  # 公共按钮的指针悬浮允许 1px 位移。
    assert page.locator("#magnetBatchDialog").evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth")
    screenshot(page, "magnet-versions-320.png")
    page.get_by_role("button", name="确认下载").focus()
    page.keyboard.press("Tab")
    close = page.get_by_role("button", name="关闭磁力导入")
    expect(close).to_be_focused()
    expect(close).to_have_css("outline-style", "solid")
    alternate = row(2)
    file_toggle = alternate.get_by_role("button", name=re.compile("选择文件"))
    file_toggle.click()
    all_files = alternate.get_by_role("button", name="全选文件")
    all_files.click()
    expect(picked(1)).not_to_be_checked()
    expect(picked(2)).to_be_checked()
    expect(alternate.get_by_role("checkbox", name=re.compile("locked.mp4"))).not_to_be_checked()
    checked_files = alternate.locator(".magnet-batch-file-label input:checked")
    while checked_files.count():
        checked_files.first.uncheck()
    expect(picked(2)).not_to_be_checked()
    expect(page.get_by_role("button", name="确认下载")).to_be_disabled()
    all_files.click()
    file_toggle.click()
    page.get_by_role("checkbox", name="允许同集多版本").check()
    picked(1).check()
    expect(picked(2)).to_be_checked()
    page.get_by_role("checkbox", name="允许同集多版本").uncheck()
    expect(picked(1)).to_be_checked()
    expect(picked(2)).not_to_be_checked()
    page.get_by_role("button", name="全选", exact=True).click()
    expect(picked(3)).to_be_checked()
    page.get_by_role("button", name="排除已归档").click()
    expect(picked(3)).not_to_be_checked()
    page.get_by_role("button", name="反选").click()
    expect(picked(2)).to_be_checked()
    expect(picked(3)).to_be_checked()
    row(2).get_by_role("button", name=re.compile("选择文件")).click()
    expect(row(2)).to_contain_text("网站广告")
    expect(row(2).get_by_role("checkbox", name=re.compile("locked.mp4"))).to_be_disabled()
    extra = row(2).get_by_role("checkbox", name=re.compile("字幕.ass"))
    extra.check()
    page.get_by_role("button", name="仅媒体").click()
    expect(extra).not_to_be_checked()
    page.locator("#magnetBatchTarget").select_option(label="光鸭·NSFW · 专用来源")
    expect(row(2).get_by_text("目录 · 其它")).to_be_hidden()
    page.locator("#magnetBatchTarget").select_option(label="qBittorrent")
    whole = row(4).get_by_role("checkbox", name=re.compile("下载整包"))
    expect(whole).not_to_be_checked()
    whole.check()
    expect(page.locator("[data-magnet-status]")).to_contain_text("1 个整包")
    assert posted == [API + "preview"]
    page.get_by_role("button", name="确认下载").click()
    expect(page.locator("[data-magnet-results] > li")).to_have_count(3)
    assert bodies[0]["items"] == [{"id": 2, "file_indexes": [0]}, {"id": 3, "file_indexes": [0]}, {"id": 4, "whole": True}]


def test_unready_requested_target_and_retry_stay_on_original_target(pages):
    from playwright.sync_api import expect

    bodies = []
    rows = [resource(i, selected=True) for i in range(1, 5)]

    def serve(route, path):
        if path == API + "preview":
            targets = choices(qb_ready=bool(bodies))
            targets[-1]["ready"] = not bodies
            route.fulfill(json={"token": f"token-{len(bodies)}", "target": "qb", "items": rows, "targets": targets})
        elif path == API + "submit":
            bodies.append(route.request.post_data_json)
            if len(bodies) == 1:
                route.fulfill(json={"total": 4, "submitted": 1, "failed": 3, "skipped": 0, "items": [
                    {"id": 1, "status": "submitted", "request_id": 100, "retryable": False},
                    {"id": 2, "status": "failed", "message": "服务暂不可用", "retryable": True},
                    {"id": 3, "status": "partial", "message": "光鸭已受理", "retryable": False},
                    {"id": 4, "status": "manual_review", "message": "qB 提交待核对", "retryable": False},
                ]})
            else:
                route.abort()
        else:
            return False
        return True

    page, posted = pages("/downloads", 390, serve)
    page.get_by_role("button", name="添加下载").click()
    page.locator("#magnetBatchText").fill("下载到qB\n" + "\n".join(link(i) for i in range(1, 5)))
    page.get_by_role("button", name="预览文件").click()
    target = page.locator("#magnetBatchTarget")
    confirm = page.get_by_role("button", name="确认下载")
    expect(target.locator("option:checked")).to_have_text("qBittorrent · 未就绪")
    expect(confirm).to_be_disabled()
    target.select_option(label="光鸭·NSFW · 专用来源")
    confirm.click()
    expect(page.locator("[data-magnet-status]")).to_contain_text("未全部受理 3 条")
    expect(page.locator("[data-magnet-results]")).to_contain_text("光鸭已受理")
    assert bodies[0]["nsfw_source_id"] == "fixture"
    page.get_by_role("button", name="重新预览可重试项").click()
    expect(target.locator("option:checked")).to_have_text("光鸭·NSFW · 专用来源 · 未就绪")
    expect(confirm).to_be_disabled()
    target.select_option(label="qBittorrent")
    row_checks = page.locator("[data-magnet-rows] .magnet-batch-item-label input")
    expect(row_checks.nth(0)).to_be_disabled()
    expect(row_checks.nth(1)).to_be_checked()
    expect(row_checks.nth(2)).to_be_disabled()
    confirm.click()
    expect(page.locator("[data-magnet-status]")).to_contain_text("请先核对下载记录")
    expect(page.get_by_role("button", name="重新预览可重试项")).to_be_hidden()
    assert bodies[1]["token"] != bodies[0]["token"]
    assert bodies[1]["target"] == "qb" and "nsfw_source_id" not in bodies[1]
    assert bodies[1]["items"] == [{"id": 2, "file_indexes": [0]}]
    assert posted.count(API + "submit") == 2


def test_agent_private_preview_failure_then_explicit_question(pages):
    from playwright.sync_api import expect

    def serve(route, path):
        if path == API + "preview" and not route.request.post_data_json["text"].startswith("这些"):
            route.fulfill(status=503, json={"error": "离线夹具暂不可用"})
        elif path == "/api/agent/query":
            body = route.request.post_data_json
            event = harness._event(1, "turn.completed", {"status": "success", "answer": "离线答复"})
            event.update(request_id=body["request_id"], session_id=body["session_id"])
            route.fulfill(body=json.dumps(event) + "\n", content_type="application/x-ndjson")
        else:
            return False
        return True

    page, posted = pages("/agent", 390, serve)
    private = "\n".join(link(i) + "&dn=" + "sample" * 180 for i in range(1, 13))
    assert len(private) > 12000
    paste(page, private)
    expect(page.get_by_text("离线夹具暂不可用", exact=True).first).to_be_attached()
    expect(page.locator("#agentPrompt")).to_have_value(private)
    assert posted == [API + "preview"]
    page.locator("#agentPrompt").press("Enter")
    page.wait_for_function("document.getElementById('agentCancelMagnet').hidden")
    assert posted == [API + "preview"] * 2
    question = "这些磁力是什么？请解释。\n" + link(21)
    page.locator("#agentPrompt").fill(question)
    page.locator("#agentPrompt").press("Enter")
    expect(page.get_by_text("离线答复", exact=True)).to_be_visible()
    assert posted == [API + "preview"] * 3 + ["/api/agent/query"]


def test_single_agent_magnet_keeps_target_card_and_txt_never_enters_chat(pages, cloud_backend):
    from playwright.sync_api import expect

    page, posted = pages("/agent", 390)
    paste(page, link(15, "离线样片.S01E15"))
    card = page.locator(".agent-download-card")
    expect(card.get_by_role("button", name="提交下载")).to_be_enabled()
    with page.expect_request("**/magnets/preview") as selected:
        card.get_by_role("button", name="选择文件").click()
    assert selected.value.post_data_json["automatic"] is False
    expect(page.locator("[data-magnet-rows] > li")).to_have_count(1)
    with page.expect_response("**/magnets/cancel"):
        page.keyboard.press("Escape")
    expect(card.get_by_role("button", name="提交下载")).to_be_enabled()
    page.locator("#agentAttachFile").set_input_files({
        "name": "fixture.txt", "mimeType": "text/plain", "buffer": (link(16) + "\n" + link(17)).encode(),
    })
    expect(page.locator("[data-magnet-rows] > li")).to_have_count(2)
    with page.expect_response("**/magnets/cancel"):
        page.locator("[data-magnet-dismiss]").click()
    expect(page.locator("#magnetBatchDialog")).to_be_hidden()
    assert posted.count(API + "cancel") == 2
    assert posted[0] == "/api/downloads/direct/preview"
    assert "/api/agent/query" not in posted and API + "submit" not in posted
    assert not cloud_backend.creates


def test_late_preview_cancels_its_token_without_replacing_current_review(pages):
    from playwright.sync_api import expect

    held = []
    cancelled = []

    def serve(route, path):
        if path == API + "preview":
            if not held:
                held.append(route)
            else:
                route.fulfill(json={"token": "second", "target": "guangya", "targets": choices(),
                                    "items": [resource(2, display_title="当前预览", selected=True)]})
        elif path == API + "cancel":
            cancelled.append(route.request.post_data_json["token"])
            route.fulfill(json={"cancelled": True})
        else:
            return False
        return True

    page, posted = pages("/downloads", 390, serve)
    for index in (1, 2):
        page.get_by_role("button", name="添加下载").click()
        page.locator("#magnetBatchText").fill(link(index))
        with page.expect_request("**/magnets/preview"):
            page.get_by_role("button", name="预览文件").click()
        if index == 1:
            page.keyboard.press("Escape")
            expect(page.locator("#magnetBatchDialog")).to_be_hidden()
    expect(page.get_by_text("当前预览", exact=True)).to_be_visible()
    with page.expect_response("**/magnets/cancel"):
        held[0].fulfill(json={"token": "first", "target": "guangya", "targets": choices(), "items": [resource(1)]})
    expect(page.get_by_text("当前预览", exact=True)).to_be_visible()
    assert cancelled == ["first"]
    assert API + "submit" not in posted


def test_confirmation_wait_keeps_card_and_requires_another_click(pages):
    from playwright.sync_api import expect

    plan_id = "plan_wait_fixture_00000001"
    clock_start = "2026-12-21T00:00:00Z"
    approval = {"plan_id": plan_id, "effect": "WRITE", "confirmation": {"action": "设置收藏"}, "preview": {},
                "expires_at": "2026-12-21T00:01:00+00:00"}
    retry_details = {"execution_started": False, "plan_id": plan_id,
                     "rate_limit": {"retry_after_seconds": 10, "retry_at_epoch": datetime.fromisoformat(clock_start).timestamp() + 10}}
    confirmation_retry = {**retry_details, "origin": "manual"}
    retry = {**retry_details, "code": "rate_limited", "message": "本次未执行业务操作。", "confirmation_retry": confirmation_retry}
    attempts = []
    snapshot = {}

    def stream(route, events):
        body = route.request.post_data_json
        for event in events:
            event.update(request_id=body["request_id"], session_id=body["session_id"], turn_id="turn-" + body["request_id"])
        route.fulfill(body="\n".join(json.dumps(event) for event in events) + "\n", content_type="application/x-ndjson")

    def serve(route, path):
        if path == "/api/agent/query":
            stream(route, [
                harness._event(1, "turn.started", {"kind": "query"}),
                harness._event(2, "model.reasoning_summary.delta", {"round": 1, "delta": "核对离线夹具。" * 80}),
                harness._event(3, "effect.approval_required", {"plan": approval}),
                harness._event(4, "turn.completed", {"status": "approval_required"}),
            ])
        elif path == "/api/agent/actions/confirm":
            body = route.request.post_data_json
            attempts.append(body)
            if len(attempts) == 1:
                snapshot.update(
                    session_id=body["session_id"], messages=[],
                    pending_approval={**approval, "confirmation_retry": confirmation_retry},
                    last_turn={"request_id": body["request_id"], "turn_id": "turn-" + body["request_id"], "status": "failed", **retry},
                )
                stream(route, [harness._event(1, "turn.started", {"kind": "confirmation"}),
                               harness._event(2, "turn.failed", retry)])
            else:
                stream(route, [harness._event(1, "turn.completed", {"status": "success", "answer": "收藏执行完成"})])
        elif snapshot and path == "/api/agent/sessions/" + snapshot["session_id"]:
            route.fulfill(json=snapshot)
        else:
            return False
        return True

    page, posted = pages("/agent", 390, serve)
    page.clock.install(time=clock_start)
    page.locator("#agentPrompt").fill("确认收藏离线样片")
    page.locator("#agentPrompt").press("Enter")
    card = page.locator(".agent-confirmation-card")
    expect(card).to_be_visible()
    page.locator(".agent-process-toggle").click()
    summary = page.locator(".agent-activity-summary")
    expect(summary).to_be_hidden()
    reveal = page.get_by_role("button", name="展开摘要")
    reveal.click()
    expect(summary).to_be_visible()
    card.evaluate("card => card.dataset.fixtureBefore = 'retained'")
    card.get_by_role("button", name="确认执行").click()
    expect(card).to_have_attribute("data-fixture-before", "retained")
    expect(card.get_by_role("button", name="重试确认")).to_be_disabled()
    expect(card.get_by_role("button", name="取消", exact=True)).to_be_enabled()
    expect(card).to_contain_text("秒后可手动确认")
    expect(summary).to_be_visible()
    assert len(attempts) == 1
    page.reload()
    expect(card.get_by_role("button", name="重试确认")).to_be_disabled()
    expect(card).to_contain_text("秒后可手动确认")
    page.clock.fast_forward(10001)
    expect(card.get_by_role("button", name="重试确认")).to_be_enabled()
    assert len(attempts) == 1
    card.get_by_role("button", name="重试确认").click()
    expect(page.get_by_text("收藏执行完成", exact=True)).to_be_visible()
    assert attempts[0]["plan_id"] == attempts[1]["plan_id"] == plan_id
    assert attempts[0]["request_id"] != attempts[1]["request_id"]
    assert posted.count("/api/agent/actions/confirm") == 2
