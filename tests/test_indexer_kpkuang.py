from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import unittest
from html import escape
from unittest.mock import AsyncMock, patch
from urllib.parse import urljoin

from app.clients.http import (
    HttpError,
    HttpInvalidResponse,
    HttpResponse,
    HttpResponseTooLarge,
    HttpSecurityError,
)
from app.indexers.errors import (
    KPKUANG_COPY_MESSAGE,
    KPKUANG_RESOURCE_STRUCTURE_MESSAGE,
    IndexerChallengeRequired,
    IndexerQueryRejected,
    IndexerRateLimited,
    IndexerTimeout,
    IndexerUnavailable,
)
from app.indexers.models import IndexerMediaSearchRequest, IndexerSearchRequest
from app.indexers.providers.base import magnet_infohash, page_observer
from app.indexers.providers.kpkuang import (
    KPKUANG_HOST_CONFIG,
    MAX_RESPONSE_BYTES,
    KPkuangAdapter,
)
from app.indexers.ranking import rank_item

API = str(KPKUANG_HOST_CONFIG["api_search_url"])
BASE = str(KPKUANG_HOST_CONFIG["base_url"])
COPY_SCRIPT_PATH = "/template/kpkuangloop/assets/js/download-links.js?v=1"
COPY_SCRIPT_URL = urljoin(BASE, COPY_SCRIPT_PATH)
COPY_SCRIPT = b"""document.addEventListener('click', function(event) {
  navigator.clipboard.writeText(event.target.closest('[data-encrypted-copy]').dataset.encryptedCopy);
});"""
COPY_SCRIPT_SHA256 = hashlib.sha256(COPY_SCRIPT).hexdigest()


def response(url, body, status=200, content_type="text/html", *, headers=None):
    if isinstance(body, str):
        body = body.encode()
    return HttpResponse(url, status, {"content-type": content_type, **(headers or {})}, body)


def candidate(id, title, year, score=10):
    return {"id": id, "score": score, "data": {"vod_name": title, "vod_year": str(year or "")}}


def api(values):
    encoded = base64.b64encode(json.dumps(values, ensure_ascii=False).encode()).decode()
    return f'cb({json.dumps({"code": 1, "js": encoded})})'


def detail_url(id):
    return urljoin(BASE, f"/voddetail/{id}.html")


def down_url(id):
    return urljoin(BASE, f"/voddown/{id}.html")


def magnet(hash, name="release"):
    return f"magnet:?xt=urn:btih:{hash}&dn={name}"


def detail_html(id, links="", *, add_default=True):
    default = f'<a href="/voddown/{id}.html">资源</a>' if add_default else ""
    return f'''<main id="main-content">
      <div class="al-detail-hero">
        <h1>作品详情</h1>
        <div class="al-detail-hero-actions">{default}{links}</div>
      </div>
      <aside><a href="/voddown/999999.html">侧栏链接</a></aside>
    </main>'''


def download_entry(id, title, value, *, kind="磁力"):
    return f'''<article class="al-download-entry">
      <div class="al-download-entry-heading">
        <span class="al-download-kind">{escape(kind)}</span>
        <h3><a href="/download/{id}-1-1-469044.html">{escape(title)}</a></h3>
      </div>
      <div class="al-download-actions">
        <button data-encrypted-copy="{escape(value, quote=True)}">复制</button>
      </div>
    </article>'''


def download_html(id, rows, *, group="1080P", sidebar=(), extra_entries=""):
    main = "".join(download_entry(id, title, value) for title, value in rows)
    side = "".join(download_entry(id, title, value) for title, value in sidebar)
    return f'''<main id="main-content">
      <div class="al-download-page">
        <div id="al-download-resources">
          <section class="al-download-group">
            <h2>{escape(group)}</h2>
            {main}{extra_entries}
          </section>
        </div>
        <aside>{side}</aside>
      </div>
    </main>
    <script src="{COPY_SCRIPT_PATH}"></script>'''


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.script_calls = []

    async def get(self, url, **kwargs):
        if url == COPY_SCRIPT_URL:
            self.script_calls.append(url)
            result = self.routes.get(url, response(url, COPY_SCRIPT, content_type="application/javascript"))
        else:
            self.calls.append(url)
            result = self.routes[url]
        if callable(result):
            result = result(url, kwargs)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result


class KPkuangTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        script_hash = patch("app.indexers.providers.kpkuang._COPY_SCRIPT_SHA256", COPY_SCRIPT_SHA256)
        script_hash.start()
        self.addCleanup(script_hash.stop)

    async def test_transient_empty_envelope_is_rechecked_but_never_called_no_results(self):
        for recover in (True, False):
            calls = []

            def respond(_url, kwargs, *, calls=calls, recover=recover):
                calls.append(kwargs)
                return response(API, api([]) if recover and len(calls) == 2 else 'cb({"code":0,"js":""})')

            http = FakeHttp({API: respond})
            with patch("app.indexers.providers.kpkuang.asyncio.sleep", new_callable=AsyncMock) as sleep:
                if recover:
                    page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("未知电影"))
                    self.assertEqual(page.items, [])
                else:
                    with self.assertRaises(IndexerUnavailable):
                        await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("未知电影"))
                self.assertEqual(sleep.await_count, 1)
                assert sleep.await_args is not None
                self.assertGreater(sleep.await_args.args[0], 5)
            self.assertEqual(len(calls), 2)
            self.assertGreater(calls[0]["params"]["ts"], 10**12)

    async def test_resource_entry_uses_its_link_title_and_size(self):
        raw = magnet("b" * 40, "release%20name") + "&tr=https%3A%2F%2Ftracker.invalid%2Fannounce"
        http = FakeHttp({
            API: response(API, api([candidate(9, "测试电影", 2023)])),
            detail_url(9): response(detail_url(9), detail_html(9)),
            down_url(9): response(
                down_url(9), download_html(9, [("测试电影.2023.2160p[3GB]", raw)], group="4K/2160P"),
            ),
        })
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("测试电影", year=2023))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0].title, "测试电影.2023.2160p[3GB]")
        self.assertEqual(page.items[0].category, "磁力资源 · 4K/2160P")
        self.assertEqual(page.items[0].size_bytes, 3 * 1000**3)
        self.assertEqual(page.items[0].magnet, raw)
        self.assertEqual(http.calls, [API, detail_url(9), down_url(9)])
        self.assertEqual(http.script_calls, [COPY_SCRIPT_URL])

    async def test_exact_episode_found_does_not_fetch_more_catalogues(self):
        http = FakeHttp({
            API: response(API, api([candidate(1, "仙逆", 2023), candidate(2, "仙逆完整版", 2023)])),
            detail_url(1): response(detail_url(1), detail_html(1)),
            down_url(1): response(
                down_url(1), download_html(1, [("仙逆.S01E01.2160p", magnet("c" * 40))], group="4K/2160P"),
            ),
        })
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("仙逆", year=2023, season=1, episode=1))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(http.calls, [API, detail_url(1), down_url(1)])

    async def test_short_queries_are_rejected_before_http(self):
        for query in ("1917", "Up", "Dune", "影", "影1"):
            with self.subTest(query=query):
                http = FakeHttp({})
                with self.assertRaises(IndexerQueryRejected):
                    await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(query))
                self.assertEqual(http.calls, [])

    async def test_supported_query_thresholds_reach_search(self):
        for query in ("三体", "影视1", "Alien", "1917特别版"):
            with self.subTest(query=query):
                http = FakeHttp({API: response(API, api([]))})
                page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(query))
                self.assertEqual(page.items, [])
                self.assertEqual(http.calls, [API])

    async def test_target_season_survives_year_filter_and_precedes_premiere(self):
        candidates = [candidate(i, "Example Show", 2023) for i in (1, 2, 3)]
        candidates.append(candidate(4, "Example Show S02", 2026))
        http = FakeHttp({
            API: response(API, api(candidates)),
            detail_url(4): response(detail_url(4), detail_html(4)),
            down_url(4): response(down_url(4), download_html(4, [
                ("Example.Show.2026.S02E12.1080p", magnet("e" * 40)),
            ])),
        })
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(
            "Example Show", year=2023, media_type="tv", season=2, episode=12,
        ))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(http.calls, [API, detail_url(4), down_url(4)])

    async def test_chinese_season_catalogue_uses_shared_position_parser(self):
        http = FakeHttp({
            API: response(API, api([candidate(1, "测试剧 第二季", 2026)])),
            detail_url(1): response(detail_url(1), detail_html(1)),
            down_url(1): response(down_url(1), download_html(1, [("测试剧.2026.S02E12", magnet("b" * 40))])),
        })
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(
            "测试剧", year=2023, media_type="tv", season=2, episode=12,
        ))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(http.calls, [API, detail_url(1), down_url(1)])

    async def test_first_season_year_still_separates_same_named_adaptations(self):
        http = FakeHttp({
            API: response(API, api([candidate(1, "三体", 2023), candidate(2, "三体 第一季", 2024)])),
            detail_url(1): response(detail_url(1), detail_html(1)),
            down_url(1): response(down_url(1), download_html(1, [("三体.2023.S01E01", magnet("a" * 40))])),
        })
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(
            "三体", year=2023, media_type="tv", season=1, episode=1,
        ))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(http.calls, [API, detail_url(1), down_url(1)])

    async def test_wrong_season_or_unproven_year_does_not_bypass_filter(self):
        for title, media_type, season in (
            ("Example Show S01", "tv", 2),
            ("Example Show S01", "tv", 1),
            ("Example Show", "tv", 2),
            ("Example Show E12", "tv", 1),
            ("Example Show S02", "movie", 2),
            ("Example Show S02", "tv", None),
        ):
            with self.subTest(title=title, media_type=media_type, season=season):
                http = FakeHttp({API: response(API, api([candidate(1, title, 2026)]))})
                page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(
                    "Example Show", year=2023, media_type=media_type, season=season, episode=12,
                ))
                self.assertEqual(page.items, [])
                self.assertEqual(http.calls, [API])

    async def test_exact_episode_is_reported_before_early_return(self):
        http = FakeHttp({
            API: response(API, api([candidate(1, "Example Show", 2023)])),
            detail_url(1): response(detail_url(1), detail_html(1)),
            down_url(1): response(down_url(1), download_html(1, [("S01E01.1080p", magnet("f" * 40))])),
        })
        reported = []
        token = page_observer.set(lambda site, page: reported.append((site, page)))
        try:
            page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create(
                "Example Show", year=2023, season=1, episode=1,
            ))
        finally:
            page_observer.reset(token)
        self.assertEqual(len(page.items), 1)
        self.assertTrue(reported)
        self.assertEqual(reported[-1][0], "kpkuang")
        self.assertFalse(reported[-1][1].complete)
        self.assertEqual(reported[-1][1].items, page.items)

    async def test_numeric_title_does_not_override_catalogue_year(self):
        http = FakeHttp({
            API: response(API, api([candidate(7, "1917 特别版", 2019)])),
            detail_url(7): response(detail_url(7), detail_html(7)),
            down_url(7): response(down_url(7), download_html(7, [("1917.2019.1080p", magnet("d" * 40))])),
        })
        page = await KPkuangAdapter(http=http).search(
            IndexerSearchRequest.create("1917 特别版", year=2019, media_type="movie"),
        )
        self.assertEqual(len(page.items), 1)

    def test_encoded_api_matches_the_verified_source_configuration(self):
        self.assertEqual(hashlib.sha256(API.encode()).hexdigest(), "5a5ae3c1824f2b9db2946af8b16cc0b9e1c59796b08a90258d2f5af3e3c2abdb")

    async def test_exports_decoded_fixed_host_config(self):
        self.assertEqual(len(KPKUANG_HOST_CONFIG["allowed_hosts"]), 2)
        self.assertTrue(BASE.startswith("https://"))
        self.assertTrue(API.startswith("https://"))

    async def test_year_candidate_and_main_container_only_with_valid_deduplicated_magnets(self):
        old, selected = 483192, 610999
        main_hash = "0123456789abcdef0123456789abcdef01234567"
        side_hash = "abcdef0123456789abcdef0123456789abcdef01"
        same_hash = magnet(main_hash, "another-name")
        rows = [
            ("三体 (2023) S01 第01-18集 [8.4GB]", magnet(main_hash)),
            ("重复条目", same_hash),
        ]
        routes = {
            API: response(API, api([candidate(old, "三体", 2021, 100), candidate(selected, "三体", 2023)]), content_type="application/javascript"),
            detail_url(selected): response(detail_url(selected), detail_html(selected, f'<a href="/voddown/{old}.html">非目标</a>')),
            down_url(selected): response(down_url(selected), download_html(
                selected,
                rows,
                sidebar=[("侧栏推荐", magnet(side_hash))],
                extra_entries=download_entry(selected, "电驴条目", magnet("d" * 40), kind="电驴"),
            )),
        }
        http = FakeHttp(routes)
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(magnet_infohash(page.items[0].magnet), main_hash)
        self.assertEqual(page.items[0].detail_url, detail_url(selected))
        self.assertEqual(page.items[0].size_bytes, 8_400_000_000)
        self.assertEqual(http.calls, [API, detail_url(selected), down_url(selected)])
        self.assertTrue(page.complete)
        self.assertFalse(page.errors)

    async def test_invalid_clipboard_links_report_partial_or_failed_verification(self):
        id = 95
        url = down_url(id)
        invalid_rows = [("损坏的下载链接", value) for value in (
            "https://[invalid", "magnet://[invalid", "ed2k://file/[broken", "not a link", "magnet:?xt=urn:btih:short",
        )]
        foreign_entry = download_entry(950, "其他作品", magnet("b" * 40))
        infohash = "a" * 40
        for found_valid in (True, False):
            with self.subTest(found_valid=found_valid):
                rows = [*invalid_rows, ("三体.2023.1080p", magnet(infohash))] if found_valid else invalid_rows
                http = FakeHttp({
                    API: response(API, api([candidate(id, "三体", 2023)])),
                    detail_url(id): response(detail_url(id), detail_html(id)),
                    url: response(url, download_html(id, rows, extra_entries=foreign_entry)),
                })
                page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

                self.assertEqual([magnet_infohash(item.magnet) for item in page.items], [infohash] if found_valid else [])
                self.assertEqual([(error.code, error.message) for error in page.errors], [
                    ("invalid_response", KPKUANG_COPY_MESSAGE),
                ])
                self.assertFalse(page.complete)
                self.assertEqual(http.calls, [API, detail_url(id), url])
                self.assertEqual(http.script_calls, [COPY_SCRIPT_URL])

    async def test_download_page_requires_the_pinned_copy_script(self):
        id = 96
        url = down_url(id)
        body = download_html(id, [("三体.2023.1080p", magnet("b" * 40))])
        body_without_script = body.replace(f'<script src="{COPY_SCRIPT_PATH}"></script>', "")
        for script_present in (True, False):
            with self.subTest(script_present=script_present):
                http = FakeHttp({
                    API: response(API, api([candidate(id, "三体", 2023)])),
                    detail_url(id): response(detail_url(id), detail_html(id)),
                    url: response(url, body if script_present else body_without_script),
                    COPY_SCRIPT_URL: response(COPY_SCRIPT_URL, COPY_SCRIPT + b"\n", content_type="application/javascript"),
                })
                page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

                self.assertEqual(page.items, [])
                self.assertEqual([(error.code, error.message) for error in page.errors], [
                    ("invalid_response", KPKUANG_COPY_MESSAGE),
                ])
                self.assertFalse(page.complete)
                self.assertEqual(http.calls, [API, detail_url(id), url])
                self.assertEqual(http.script_calls, [COPY_SCRIPT_URL] if script_present else [])

    async def test_release_position_is_preserved_for_existing_shared_ranker(self):
        id = 77
        rows = [
            ("三体 (2023) S01 第06集 [4GB]", magnet("1111111111111111111111111111111111111111")),
            ("三体 (2023) S01 第07集 [4GB]", magnet("2222222222222222222222222222222222222222")),
        ]
        routes = {
            API: response(API, api([candidate(id, "三体", 2023)]), content_type="application/javascript"),
            detail_url(id): response(detail_url(id), detail_html(id, '<span>challenge-platform</span>')),
            down_url(id): response(down_url(id), download_html(id, rows)),
        }
        page = await KPkuangAdapter(http=FakeHttp(routes)).search(
            IndexerSearchRequest.create("三体", year=2023, season=1, episode=6)
        )
        media = IndexerMediaSearchRequest.create(title="三体", year=2023, season=1, episode=6)
        ranked = [rank_item(item, media=media, fallback_query="三体") for item in page.items]
        self.assertEqual(len(ranked), 2)
        self.assertIn("episode_exact", ranked[0].match_reasons)
        self.assertIn("episode_conflict", ranked[1].match_reasons)

    async def test_empty_results_are_success_and_malformed_jsonp_is_invalid(self):
        page = await KPkuangAdapter(http=FakeHttp({API: response(API, api([]), content_type="application/javascript")})).search(
            IndexerSearchRequest.create("nothing")
        )
        self.assertEqual(page.items, [])
        self.assertTrue(page.complete)
        with self.assertRaises(HttpInvalidResponse):
            await KPkuangAdapter(http=FakeHttp({API: response(API, b"not jsonp")})).search(IndexerSearchRequest.create("三体"))

    async def test_verification_messages_distinguish_phase_and_evidence(self):
        detail = detail_url(80)
        private_body = "<html><title>Just a moment</title><p>private-upstream-marker</p></html>"
        cases = (
            (API, api([]), 200, {"cf-mitigated": "challenge"}, "搜索接口要求人机验证，本次未完成检索"),
            (API, "private-upstream-marker", 401, {}, "搜索接口访问受限，本次未完成检索"),
            (API, private_body, 200, {}, "搜索接口出现疑似访问验证特征，本次未完成检索"),
            (detail, detail_html(80), 200, {"cf-mitigated": "challenge"},
             "作品详情或资源页要求人机验证，本次未完成资源核验"),
            (detail, "private-upstream-marker", 403, {}, "作品详情或资源页访问受限，本次未完成资源核验"),
            (detail, private_body, 200, {}, "作品详情或资源页出现疑似访问验证特征，本次未完成资源核验"),
        )
        for url, body, status, headers, message in cases:
            with self.subTest(message=message):
                http = FakeHttp({
                    API: response(API, api([candidate(id, "三体", 2023) for id in (80, 81)])),
                    url: response(url, body, status=status, headers=headers),
                })
                with self.assertRaises(IndexerChallengeRequired) as caught:
                    await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

                self.assertEqual(caught.exception.public_message, message)
                self.assertEqual(http.calls, [API] if url == API else [API, detail])

    async def test_unrecognized_detail_reports_structure_failure_without_claiming_verification(self):
        detail = detail_url(80)
        cases = {
            "missing_hero": '<main id="main-content">private-upstream-marker</main>',
            "missing_heading": detail_html(80).replace("<h1>作品详情</h1>", ""),
            "renamed_actions": detail_html(80).replace("al-detail-hero-actions", "new-actions"),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                http = FakeHttp({
                    API: response(API, api([candidate(80, "三体", 2023)])),
                    detail: response(detail, body),
                })
                with self.assertRaises(HttpInvalidResponse) as caught:
                    await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

                self.assertEqual(caught.exception.public_message, KPKUANG_RESOURCE_STRUCTURE_MESSAGE)
                self.assertEqual(http.calls, [API, detail])
                self.assertEqual(http.script_calls, [])

    async def test_unrecognized_download_page_reports_structure_failure_after_valid_detail(self):
        id = 80
        url = down_url(id)
        body = download_html(id, [("三体.2023.1080p", magnet("a" * 40))])
        for marker in ("al-download-resources", "al-download-group", "al-download-entry"):
            with self.subTest(marker=marker):
                http = FakeHttp({
                    API: response(API, api([candidate(id, "三体", 2023)])),
                    detail_url(id): response(detail_url(id), detail_html(id)),
                    url: response(url, body.replace(marker, "new-layout")),
                })
                page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))

                self.assertEqual(page.items, [])
                self.assertEqual([(error.code, error.message) for error in page.errors], [
                    ("invalid_response", KPKUANG_RESOURCE_STRUCTURE_MESSAGE),
                ])
                self.assertFalse(page.complete)
                self.assertEqual(http.calls, [API, detail_url(id), url])
                self.assertEqual(http.script_calls, [])

    async def test_partial_detail_timeout_keeps_collected_items(self):
        first, second = 91, 92
        routes = {
            API: response(API, api([candidate(first, "星际旅行", 2024), candidate(second, "星际旅行", 2023)]), content_type="application/javascript"),
            detail_url(first): response(detail_url(first), detail_html(first)),
            down_url(first): response(
                down_url(first), download_html(first, [("星际旅行 (2024) [1GB]", magnet("7" * 40))]),
            ),
            detail_url(second): TimeoutError("test timeout"),
        }
        page = await KPkuangAdapter(http=FakeHttp(routes)).search(IndexerSearchRequest.create("星际旅行"))
        self.assertEqual(len(page.items), 1)
        self.assertFalse(page.complete)
        self.assertEqual(page.errors[0].code, "timeout")

    async def test_wrong_candidate_or_external_download_link_is_not_followed(self):
        id = 94
        body = detail_html(
            id,
            '<a href="/voddown/940.html">其他作品</a><a href="https://example.invalid/voddown/94.html">外部链接</a>',
            add_default=False,
        ).replace("</aside>", '<a href="/voddown/94.html">侧栏资源链接</a></aside>')
        routes = {
            API: response(API, api([candidate(id, "三体", 2023)]), content_type="application/javascript"),
            detail_url(id): response(detail_url(id), body),
        }
        http = FakeHttp(routes)
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", year=2023))
        self.assertEqual(page.items, [])
        self.assertTrue(page.complete)
        self.assertFalse(page.errors)
        self.assertEqual(http.calls, [API, detail_url(id)])
        self.assertEqual(http.script_calls, [])

    async def test_body_limit_and_nonfirst_page_do_not_expand_requests(self):
        with self.assertRaises(HttpResponseTooLarge):
            await KPkuangAdapter(http=FakeHttp({API: response(API, b"x" * (MAX_RESPONSE_BYTES + 1))})).search(
                IndexerSearchRequest.create("三体")
            )
        http = FakeHttp({})
        page = await KPkuangAdapter(http=http).search(IndexerSearchRequest.create("三体", page=2))
        self.assertEqual(page.items, [])
        self.assertEqual(http.calls, [])


    async def test_candidate_resolution_stops_after_rate_limit_challenge_or_security_error(self):
        first_hash = "1111111111111111111111111111111111111111"
        for stage in ("detail", "download"):
            for error_type in (IndexerRateLimited, IndexerChallengeRequired, HttpSecurityError):
                with self.subTest(stage=stage, error=error_type.code):
                    values = [candidate(id, "边界测试剧集", 2024) for id in (801, 802, 803)]
                    routes: dict[str, HttpResponse | HttpError] = {
                        API: response(API, api(values), content_type="application/javascript"),
                        detail_url(801): response(detail_url(801), detail_html(801)),
                        down_url(801): response(down_url(801), download_html(801, [("主资源", magnet(first_hash))])),
                        detail_url(802): response(detail_url(802), detail_html(802)),
                        detail_url(803): response(detail_url(803), detail_html(803)),
                        down_url(803): response(down_url(803), download_html(803, [])),
                    }
                    stop_url = detail_url(802) if stage == "detail" else down_url(802)
                    routes[stop_url] = (
                        response(stop_url, "<title>Just a moment</title>")
                        if error_type is IndexerChallengeRequired else error_type("upstream stop")
                    )

                    http = FakeHttp(routes)
                    page = await KPkuangAdapter(http=http).search(
                        IndexerSearchRequest.create("边界测试剧集", year=2024)
                    )
                    self.assertEqual([magnet_infohash(item.magnet) for item in page.items], [first_hash])
                    self.assertFalse(page.complete)
                    self.assertEqual([error.code for error in page.errors], [error_type.code])
                    if error_type is IndexerChallengeRequired:
                        self.assertEqual(
                            page.errors[0].message, "作品详情或资源页出现疑似访问验证特征，本次未完成资源核验"
                        )
                    calls = [API, detail_url(801), down_url(801), detail_url(802)]
                    self.assertEqual(http.calls, calls if stage == "detail" else [*calls, stop_url])

    async def test_reported_partial_items_survive_cancellation_during_next_candidate(self):
        first_hash = "2222222222222222222222222222222222222222"
        second_detail_started = asyncio.Event()

        async def wait_on_second_detail(_url, _kwargs):
            second_detail_started.set()
            await asyncio.Event().wait()

        routes = {
            API: response(API, api([candidate(901, "部分结果测试", 2025), candidate(902, "部分结果测试", 2025)]), content_type="application/javascript"),
            detail_url(901): response(detail_url(901), detail_html(901)),
            down_url(901): response(down_url(901), download_html(901, [("主资源", magnet(first_hash))])),
            detail_url(902): wait_on_second_detail,
        }
        reported = []
        token = page_observer.set(lambda site_id, page: reported.append((site_id, page)))
        task = asyncio.create_task(
            KPkuangAdapter(http=FakeHttp(routes)).search(
                IndexerSearchRequest.create("部分结果测试", year=2025)
            )
        )
        try:
            await asyncio.wait_for(second_detail_started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            page_observer.reset(token)

        self.assertTrue(reported)
        site_id, partial = reported[-1]
        self.assertEqual(site_id, "kpkuang")
        self.assertFalse(partial.complete)
        self.assertEqual([magnet_infohash(item.magnet) for item in partial.items], [first_hash])

    async def test_all_detail_timeouts_raise_typed_timeout(self):
        id = 93
        routes = {
            API: response(API, api([candidate(id, "星际旅行", 2024)]), content_type="application/javascript"),
            detail_url(id): TimeoutError("test timeout"),
        }
        with self.assertRaises(IndexerTimeout):
            await KPkuangAdapter(http=FakeHttp(routes)).search(IndexerSearchRequest.create("星际旅行"))


if __name__ == "__main__":
    unittest.main()
