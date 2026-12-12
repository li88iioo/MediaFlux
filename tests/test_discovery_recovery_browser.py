"""Chromium regressions through the discovery pages, HTTP routes, and SQLite."""
import json
import unittest
from contextlib import contextmanager
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from app import config, database
from app.indexers import downloads
from app.indexers.models import IndexerCapabilities, IndexerItem, IndexerPage, IndexerProviderError
from app.indexers.providers.base import DirectResultAdapter
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService
from app.modules import download_dispatcher
from app.modules.download_dispatcher import DownloadInput
from app.repositories import discovery
from app.repositories.download_requests import get_download_request, update_download_request
from tests.test_agent_kernel_browser import _chromium_executable, sync_playwright
from tests.test_discovery_api import FakeDiscoveryService, _BaseClientTests
from tests.test_free_calendar_browser import blank_payload, synthetic_entry

if sync_playwright is not None:
    from playwright.sync_api import expect


class Site(DirectResultAdapter):
    default_enabled = True
    capabilities = IndexerCapabilities(True, ("magnet",))

    def __init__(self, site_id):
        self.site_id = self.site_name = site_id
        self.base_url = f"https://{site_id}.invalid"
        self.recovered = False
        self.calls = []

    async def search(self, request):
        number = request.page
        self.calls.append((number, request.retry, self.recovered, request.sort_mode))
        is_nyaa = self.site_id == "nyaa"
        item = IndexerItem(
            self.site_id, self.site_name, f"Detail 2024 {self.site_id} page-{number}",
            download_state="ready", download_kinds=("magnet",),
            magnet="magnet:?xt=urn:btih:" + f"{number + 10 * is_nyaa:040x}",
        )
        errors = (IndexerProviderError(self.site_id, "timeout", "fixture detail timeout"),) if (
            is_nyaa and number == 1 and not self.recovered
        ) else ()
        has_more = (is_nyaa or self.site_id == "btbtla") and (number == 1 or number == 2 and self.recovered)
        return IndexerPage([item], number, has_more, True, errors=errors)


class SortSite(Site):
    async def search(self, request):
        page = await super().search(request)
        small = page.items[0]
        small.seeders, small.size_bytes = 100, 100
        if request.page == 1:
            small.title = "Detail 2024 Cut A"
            large = IndexerItem(
                self.site_id, self.site_name, "Detail 2024 Cut B",
                seeders=1, size_bytes=1000, download_state="ready", download_kinds=("magnet",),
                magnet="magnet:?xt=urn:btih:" + "b" * 40,
            )
            # The source paginates the result window by the requested ordering.
            # BTBtla uses this convention before the aggregate layer sees the page.
            page.items = [large] if request.sort_mode == "size_desc" else [small]
        return page


@unittest.skipIf(sync_playwright is None, "系统环境未安装 Playwright")
class TestSearchBrowser(_BaseClientTests):
    def setUp(self):
        super().setUp()
        database.init_db()
        self.authenticate()
        self.mutations = []
        self.search_calls = []
        self.held = []
        self.hold_post = False
        self.hold_batch = False
        self.drop_sort = False
        self.drop_receipt = ""
        self.dropped_receipts = []

    @contextmanager
    def browser(self, path, *, width=390, touch=False):
        assert sync_playwright is not None
        with sync_playwright() as playwright:
            executable = _chromium_executable(playwright)
            browser = playwright.chromium.launch(executable_path=executable, headless=True, args=[
                "--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking",
            ])
            context = browser.new_context(viewport={"width": width, "height": 568 if width == 320 else 860},
                                          is_mobile=touch, has_touch=touch, service_workers="block")
            context.route("**/*", self.route)
            context.route_web_socket("**/*", lambda socket: socket.close())
            page = context.new_page()
            page.set_default_timeout(2800)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://testserver" + path, wait_until="domcontentloaded")
            try:
                yield page
                assert not errors, errors
            finally:
                browser.close()

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "testserver":
            route.abort()
            return
        if url.path.startswith(("/discovery-poster/", "/discovery-calendar-poster/")):
            route.fulfill(status=404, body="")
            return
        path = url.path + ("?" + url.query if url.query else "")
        if request.method not in ("GET", "HEAD") and not url.path.startswith(
            ("/api/indexers/search", "/api/indexers/download", "/api/discovery/calendar/refresh", "/api/discovery/watchlist")
        ):
            route.abort()
            return
        if path == "/api/indexers/search":
            search = json.loads(request.post_data)
            if self.drop_sort and (search["page"], search["sort_mode"]) == (1, "size_desc"):
                self.drop_sort = False
                self.search_calls.append((search, {"interrupted": True}))
                route.abort()
                return
        response = self.client.request(
            request.method, path, content=request.post_data_buffer,
            headers={key: request.headers[key] for key in ("accept", "content-type", "x-csrf-token")
                     if key in request.headers},
        )
        if path == "/api/indexers/search":
            terminal = next((json.loads(line[6:]) for line in reversed(response.text.splitlines())
                             if line.startswith("data: ")), {})
            self.search_calls.append((json.loads(request.post_data), terminal))
        if path.startswith("/api/discovery/watchlist") and request.method != "GET":
            self.mutations.append((request.method, path, response.status_code, response.json()))
            if request.method == "POST" and self.hold_post:
                self.held.append((route, response))
                return
        if path == "/api/indexers/download/batch" and self.hold_batch:
            self.held.append((route, response))
            return
        if url.path == self.drop_receipt:
            self.drop_receipt = ""
            self.dropped_receipts.append(response)
            route.abort()
            return
        self.fulfill(route, response)

    @staticmethod
    def fulfill(route, response):
        route.fulfill(status=response.status_code, content_type=response.headers.get("content-type"),
                      body=response.content)

    @contextmanager
    def resources(self, service, **browser_options):
        get = config.get_bool
        with (
            patch("app.routes.indexers_api.get_indexer_service", return_value=service),
            patch("app.routes.discovery_api.get_discovery_service", return_value=FakeDiscoveryService()),
            patch.object(config, "get_bool", side_effect=lambda key, *args, **kwargs:
                         True if key == "INDEXER_SEARCH_ENABLED" else get(key, *args, **kwargs)),
            self.browser("/discovery?detail_provider=tmdb&detail_type=movie&detail_id=123&resource_focus=1",
                         **browser_options) as page,
        ):
            yield page

    def test_cross_site_recheck_refreshes_the_terminal_page(self):
        nyaa, mikan = Site("nyaa"), Site("mikan")
        registry = IndexerRegistry({"nyaa": nyaa, "mikan": mikan})
        service = IndexerService(registry=registry, result_store=IndexerResultStore(), cache_ttl_seconds=120)
        with self.resources(service) as page:
            more = page.locator(".discovery-resource-load-more")
            expect(more).to_be_visible()
            assert len(self.search_calls) == 1, self.search_calls
            assert {site["site_id"] for site in self.search_calls[0][1]["site_statuses"]} == {"nyaa", "mikan"}
            more.click()
            expect(more).to_be_hidden()
            assert self.search_calls[-1][0]["sites"] == ["nyaa"]
            assert self.search_calls[-1][1]["cached"] is False
            nyaa.recovered = True
            page.locator('[data-resource-site-filter="nyaa"]').focus()
            retry = page.locator('[data-resource-site-retry="nyaa"][data-resource-retry-page="1"]')
            expect(retry).to_be_visible()
            retry.click()
            expect(more).to_be_visible()
            assert self.search_calls[-1][0]["retry"] is True
            more.click()
            expect(page.locator('[data-discovery-resource-list]')).to_contain_text('page-2')
            body, refreshed = self.search_calls[-1]
            assert body["retry"] is True
            assert (body["page"], body["sites"], refreshed["cached"], refreshed["has_more"]) == (2, ["nyaa"], False, True)
            assert refreshed["site_statuses"][0]["next_page"] == 3
            more.click()
            expect(page.locator('[data-discovery-resource-list]')).to_contain_text('page-3')
            expect(more).to_be_hidden()
            assert [(number, fresh) for number, _, fresh, _ in nyaa.calls] == [
                (1, False), (2, False), (1, True), (2, True), (3, True),
            ]
            assert len(mikan.calls) == 1

    def test_sort_disconnect_retries_first_page_before_advancing(self):
        site = SortSite("btbtla")
        service = IndexerService(registry=IndexerRegistry({"btbtla": site}), result_store=IndexerResultStore())
        with self.resources(service) as page:
            more = page.locator(".discovery-resource-load-more")
            rows = page.locator("[data-discovery-resource-list]")
            expect(more).to_be_visible()
            expect(rows).to_contain_text("Cut A")
            self.drop_sort = True
            page.locator("[data-resource-sort]").select_option("size_desc")
            expect(page.locator("[data-resource-notice]")).to_contain_text("排序刷新失败")
            expect(rows).to_contain_text("Cut A")
            expect(more).to_have_text("重试排序")
            more.click()
            expect(rows).to_contain_text("Cut B")
            expect(rows).not_to_contain_text("Cut A")
            expect(more).to_have_text("加载更多资源")
            more.click()
            expect(rows).to_contain_text("page-2")
            assert [(call["page"], call["sort_mode"]) for call, _ in self.search_calls] == [
                (1, "relevance_desc"), (1, "size_desc"), (1, "size_desc"), (2, "size_desc"),
            ]
            assert [(number, sort) for number, _, _, sort in site.calls] == [
                (1, "relevance_desc"), (1, "size_desc"), (2, "size_desc"),
            ]

    def test_single_supplement_keeps_the_accepted_qb_target(self):
        self.check_download_supplement(batch=False, width=320)

    def test_cross_page_supplement_keeps_accepted_qb_targets(self):
        self.check_download_supplement(batch=True, width=390)

    def test_batch_receipt_survives_sort_hiding_the_submitted_resource(self):
        site = SortSite("btbtla")
        service = IndexerService(registry=IndexerRegistry({"btbtla": site}), result_store=IndexerResultStore())
        with (
            patch.object(downloads, "download_target_readiness", return_value={"qb": True, "guangya": True}),
            patch.object(downloads, "guangya_download_credential_generation", return_value=1),
            patch.object(download_dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "fixture-qb"}) as qb,
            patch.object(download_dispatcher, "_submit_guangya", return_value={"ok": True, "task_id": "fixture-gy"}) as gy,
            self.resources(service, width=390, touch=True) as page,
        ):
            rows = page.locator("[data-resource-result-id]")
            cut_a = rows.filter(has_text="Cut A")
            cut_b = rows.filter(has_text="Cut B")
            sort = page.locator("[data-resource-sort]")
            self.hold_batch = True
            cut_a.locator(".discovery-resource-select").check()
            page.locator('[data-resource-batch-target="qb"]').tap()
            page.locator("#appConfirmSubmit").tap()
            sort.select_option("size_desc")
            expect(cut_b).to_be_visible()
            expect(cut_a).to_have_count(0)
            assert len(self.held) == 1
            response = self.held[0][1].json()["items"][0]
            assert response["succeeded"] == ["qb"]
            self.fulfill(*self.held.pop())
            expect(cut_b.locator(".discovery-resource-select")).to_be_enabled()
            expect(cut_b.locator('[data-resource-submit-target="qb"]')).to_be_enabled()
            expect(page.locator("[data-resource-notice]")).to_contain_text("成功 1")

            sort.select_option("relevance_desc")
            expect(cut_a.locator(".discovery-resource-select")).to_be_checked()
            expect(cut_a.locator('[data-resource-submit-target="qb"]')).to_be_disabled()
            expect(cut_a.locator(".discovery-resource-item-status")).to_have_text("已提交：qb")
            with page.expect_response(lambda response: urlsplit(response.url).path == "/api/indexers/download") as pending:
                cut_a.locator('[data-resource-submit-target="guangya"]').tap()
            refreshed = self.search_calls[-1][1]["items"][0]
            assert refreshed["result_id"] != response["result_id"]
            assert json.loads(pending.value.request.post_data or "{}")["result_id"] == refreshed["result_id"]
            supplement = pending.value.json()
            assert supplement["request_id"] == response["request_id"] and supplement["succeeded"] == ["guangya"]
            expect(cut_a.locator(".discovery-resource-select")).not_to_be_checked()
            expect(cut_a.locator(".discovery-resource-item-status")).to_have_text("已提交：qb + guangya")
            qb.assert_called_once()
            gy.assert_called_once()

    def test_history_resubmit_lost_receipt_is_unknown_and_blocks_replay(self):
        site = Site("btbtla")
        service = IndexerService(registry=IndexerRegistry({"btbtla": site}), result_store=IndexerResultStore())
        original = download_dispatcher.create_request(
            DownloadInput(kind="magnet", title="Detail 2024", source_value="magnet:?xt=urn:btih:" + f"{1:040x}"),
            "", "", origin="indexer:btbtla",
        )["id"]
        update_download_request(original, status="completed", qb_status="completed")
        get = download_dispatcher.get
        with (
            patch.object(downloads, "download_target_readiness", return_value={"qb": True, "guangya": True}),
            patch.object(downloads, "guangya_download_credential_generation", return_value=1),
            patch.object(download_dispatcher, "get", side_effect=lambda key, *args:
                         "http://127.0.0.1:1" if key == "QB_URL" else get(key, *args)),
            patch.object(download_dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "fixture-qb"}) as qb,
            self.resources(service, width=390, touch=True) as page,
        ):
            row = page.locator("[data-resource-result-id]").filter(has_text="page-1")
            row.locator('[data-resource-submit-target="qb"]').tap()
            notice = page.locator("#discovery-dialog-notice")
            expect(notice).to_contain_text(f"请求 #{original}")
            self.drop_receipt = "/api/indexers/download/resubmit"
            notice.get_by_role("button", name="重新提交").tap()
            expect(notice).to_contain_text("状态未知")
            expect(notice.get_by_role("link", name="查看任务")).to_have_attribute("href", "/downloads")
            assert len(self.dropped_receipts) == 1
            response = self.dropped_receipts[0]
            payload = response.json()
            assert response.status_code == 200 and payload["status"] == "submitted"
            successor = payload["request_id"]
            assert successor != original and payload["succeeded"] == ["qb"]
            request = get_download_request(successor)
            assert request is not None and request["qb_status"] == "submitted"
            expect(row.locator("[data-resource-submit-target]:enabled")).to_have_count(0)
            expect(row.locator(".discovery-resource-select")).to_be_disabled()
            expect(row.locator(".discovery-resource-item-status")).to_contain_text("提交状态未知")
            qb.assert_called_once()

    def check_download_supplement(self, *, batch, width):
        site = Site("btbtla")
        service = IndexerService(registry=IndexerRegistry({"btbtla": site}), result_store=IndexerResultStore())
        seen = set()

        def submit_guangya(row, **_):
            if not batch or row["id"] in seen:
                return {"ok": True, "task_id": f"fixture-gy-{row['id']}"}
            seen.add(row["id"])
            return {"ok": False, "error": "离线夹具首轮提交失败"}

        endpoint = "/api/indexers/download/batch" if batch else "/api/indexers/download"
        count = 2 if batch else 1
        with (
            patch.object(downloads, "download_target_readiness", return_value={"qb": True, "guangya": True}),
            patch.object(downloads, "guangya_download_credential_generation", return_value=1),
            patch.object(download_dispatcher, "_submit_qb",
                         side_effect=lambda row, **_: {"ok": True, "task_id": f"fixture-qb-{row['id']}"}) as qb,
            patch.object(download_dispatcher, "_submit_guangya", side_effect=submit_guangya) as guangya,
            self.resources(service, width=width, touch=True) as page,
        ):
            rows = page.locator("[data-resource-result-id]")
            rows.filter(has_text="page-1").locator(".discovery-resource-select").check()
            if batch:
                page.locator(".discovery-resource-load-more").tap()
                rows.filter(has_text="page-2").locator(".discovery-resource-select").check()
            attribute = "data-resource-batch-target" if batch else "data-resource-submit-target"

            def button(target):
                return page.locator(f'[{attribute}="{target}"]')

            def submit(target):
                with page.expect_response(lambda response: urlsplit(response.url).path == endpoint) as pending:
                    button(target).tap()
                    if batch:
                        expect(page.locator("#appConfirmTitle")).to_have_text(f"提交 {count} 条资源？")
                        page.locator("#appConfirmSubmit").tap()
                response = pending.value
                assert response.ok, response.text()
                assert json.loads(response.request.post_data or "{}")["target"] == target
                payload = response.json()
                return payload["items"] if batch else [payload]

            first = submit("both" if batch else "qb")
            assert len(first) == count
            assert all(item["succeeded"] == ["qb"] and item["failed"] == (["guangya"] if batch else []) for item in first)
            expect(rows.locator(".discovery-resource-select:checked")).to_have_count(count)
            expect(button("qb")).to_be_disabled()
            expect(button("guangya")).to_be_enabled()

            second = submit("guangya")
            assert {item["request_id"] for item in first} == {item["request_id"] for item in second}
            assert all(item["succeeded"] == ["guangya"] for item in second)
            for item in second:
                request = get_download_request(item["request_id"])
                assert request is not None and request["qb_status"] == request["gy_status"] == "submitted"
            expect(rows.locator(".discovery-resource-select:checked")).to_have_count(0)
            expect(rows.locator("[data-resource-submit-target]:enabled")).to_have_count(0)
            for target in ("qb", "guangya", "both"):
                expect(page.locator(f'[data-resource-batch-target="{target}"]')).to_be_disabled()
            assert rows.locator(".discovery-resource-item-status").all_text_contents() == ["已提交：qb + guangya"] * count
            assert qb.call_count == count and guangya.call_count == count * (2 if batch else 1)
            assert page.evaluate("document.documentElement.scrollWidth") <= width

    def test_calendar_stale_delete_refreshes_without_removing_the_replacement(self):
        snapshot = blank_payload()
        program = synthetic_entry(31, tmdb_id="6100")
        snapshot["days"][2]["items"] = [program]
        service = SimpleNamespace(get_week=lambda **_: snapshot)
        original = discovery.add_media_watchlist("tmdb", "6100", "tv")
        assert original is not None
        with (
            patch("app.routes.discovery_api.get_calendar_service", return_value=service),
            self.browser("/discovery/calendar", touch=True) as page,
        ):
            button = page.locator(f'[data-stable-id="{program["stable_id"]}"] .discovery-watchlist-action')
            expect(button).to_have_attribute("aria-pressed", "true")
            assert discovery.delete_calendar_watchlist(original)
            replacement = discovery.add_media_watchlist("tmdb", "6100", "tv")
            assert replacement is not None and replacement != original

            button.tap()
            status = page.locator("#calendar-status")
            expect(status).to_contain_text("收藏状态已变化")
            expect(button).to_have_attribute("aria-pressed", "true")
            expect(button).to_be_enabled()
            assert len(self.mutations) == 1 and self.mutations[0][2:] == (200, {"success": True, "removed": False})
            assert discovery.get_media_watchlist_by_id(replacement) is not None
            assert page.evaluate("document.documentElement.scrollWidth") <= 390

            button.tap()
            expect(status).to_have_text("已移出探索收藏")
            expect(button).to_have_attribute("aria-pressed", "false")
            assert [call[0] for call in self.mutations] == ["DELETE", "DELETE"]
            assert self.mutations[0][1] != self.mutations[1][1]
            assert self.mutations[1][3]["removed"] is True
            assert discovery.get_media_watchlist_by_id(replacement) is None

    def test_calendar_reconciles_lost_commit_receipt_before_the_next_click(self):
        snapshot = blank_payload()
        program = synthetic_entry(31, tmdb_id="6100")
        snapshot["days"][2]["items"] = [program]
        service = SimpleNamespace(get_week=lambda **_: snapshot)
        with (
            patch("app.routes.discovery_api.get_calendar_service", return_value=service),
            self.browser("/discovery/calendar", width=320, touch=True) as page,
        ):
            button = page.locator(f'[data-stable-id="{program["stable_id"]}"] .discovery-watchlist-action')
            expect(button).to_have_attribute("data-watchlist-key", "tmdb:tv:6100")
            self.drop_receipt = "/api/discovery/watchlist"
            button.tap()
            status = page.locator("#calendar-status")
            expect(status).to_contain_text("已重新核对")
            expect(button).to_have_attribute("aria-pressed", "true")
            expect(button).to_have_attribute("aria-busy", "false")
            assert discovery.get_media_watchlist("tmdb", "6100", "tv") is not None
            assert [call[0] for call in self.mutations] == ["POST"]

            self.drop_receipt = "/api/discovery/watchlist/tmdb/tv/6100"
            button.tap()
            expect(status).to_contain_text("已重新核对")
            expect(button).to_have_attribute("aria-pressed", "false")
            expect(button).to_have_attribute("aria-busy", "false")
            assert discovery.get_media_watchlist("tmdb", "6100", "tv") is None
            assert [call[0] for call in self.mutations] == ["POST", "DELETE"]
            assert page.evaluate("document.documentElement.scrollWidth") <= 320

    def test_calendar_delayed_receipt_cannot_delete_through_an_ambiguous_alias(self):
        self.check_delayed_calendar_save(ambiguous=True)

    def test_calendar_rejected_old_save_refreshes_identity_before_the_next_click(self):
        snapshot = blank_payload()
        old = synthetic_entry(31, tmdb_id="6100")
        snapshot["days"][2]["items"] = [old]
        service = SimpleNamespace(get_week=lambda **_: snapshot)
        with (
            patch("app.routes.discovery_api.get_calendar_service", return_value=service),
            self.browser("/discovery/calendar", touch=True) as page,
        ):
            button = page.locator(f'[data-stable-id="{old["stable_id"]}"] .discovery-watchlist-action')
            expect(button).to_have_attribute("data-watchlist-key", "tmdb:tv:6100")
            snapshot["days"][2]["items"] = [dict(old, tmdb_id="6200")]
            button.tap()
            expect(button).to_have_attribute("data-watchlist-key", "tmdb:tv:6200")
            expect(button).to_have_attribute("aria-pressed", "false")
            expect(page.locator("#calendar-status")).to_contain_text("已重新核对")
            assert [mutation[2] for mutation in self.mutations] == [409]
            assert discovery.get_media_watchlist("tmdb", "6100", "tv") is None
            assert discovery.get_media_watchlist("tmdb", "6200", "tv") is None

            button.tap()
            expect(button).to_have_attribute("aria-pressed", "true")
            expect(button).to_have_attribute("aria-busy", "false")
            assert [mutation[2] for mutation in self.mutations] == [409, 200]
            assert discovery.get_media_watchlist("tmdb", "6200", "tv") is not None

    def test_calendar_delayed_receipt_keeps_verified_unique_aliases_linked(self):
        self.check_delayed_calendar_save(ambiguous=False)

    def check_delayed_calendar_save(self, *, ambiguous):
        snapshot = blank_payload()
        old = synthetic_entry(11, tmdb_id="", douban_id="1100")
        snapshot["days"][2]["items"] = [old]
        service = SimpleNamespace(get_week=lambda **_: snapshot)
        with patch("app.routes.discovery_api.get_calendar_service", return_value=service):
            with self.browser("/discovery/calendar") as page:
                button = page.locator(f'[data-stable-id="{old["stable_id"]}"] .discovery-watchlist-action')
                expect(button).to_have_attribute("data-watchlist-key", "douban:tv:1100")
                self.hold_post = True
                button.click()
                expect(button).to_have_attribute("aria-busy", "true")
                deadline = monotonic() + 2
                while not self.held and monotonic() < deadline:
                    page.wait_for_timeout(10)
                assert self.held and self.mutations[0][2] == 200, self.mutations
                assert discovery.get_media_watchlist("douban", "1100", "tv") is not None
                upgraded = dict(old, tmdb_id="42")
                other = synthetic_entry(19, source="youku", tmdb_id="42", douban_id="2200" if ambiguous else "1100")
                snapshot["days"][2]["items"] = [upgraded, other]
                payload = self.client.get("/api/discovery/calendar").json()
                assert [card["watchlist"]["in_watchlist"] for card in payload["days"][2]["items"]] == [not ambiguous] * 2
                page.locator("#calendar-refresh").click()
                expect(button).to_have_attribute("data-watchlist-key", "tmdb:tv:42")
                with page.expect_response(lambda response: response.request.method == "GET"
                                          and urlsplit(response.url).path == "/api/discovery/calendar"):
                    self.fulfill(*self.held.pop())
                expect(button).to_have_attribute("aria-busy", "false")
                unrelated = page.locator(f'[data-stable-id="{other["stable_id"]}"] .discovery-watchlist-action')
                for control in (button, unrelated):
                    expect(control).to_have_attribute("aria-pressed", str(not ambiguous).lower())
                self.hold_post = False
                unrelated.click()
                expect(unrelated).to_have_attribute("aria-busy", "false")
                if ambiguous:
                    assert [mutation[0] for mutation in self.mutations] == ["POST", "POST"]
                    assert discovery.get_media_watchlist("douban", "1100", "tv") is not None
                    assert discovery.get_media_watchlist("tmdb", "42", "tv") is not None
                else:
                    assert [mutation[0] for mutation in self.mutations] == ["POST", "DELETE"]
                    assert self.mutations[-1][1].startswith("/api/discovery/watchlist/tmdb/tv/42?")
                    assert self.mutations[-1][3]["removed"] is True
                    assert discovery.get_media_watchlist("douban", "1100", "tv") is None
