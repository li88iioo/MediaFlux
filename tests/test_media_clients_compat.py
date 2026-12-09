"""Jellyfin 12 与 Emby/Jellyfin 10.x 兼容客户端契约。"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import Mock, call, patch

import requests

from app import services
from app.clients.base import MediaItem, MediaServerClient
from app.clients.emby import EmbyClient
from app.clients.jellyfin import JellyfinClient
from app.modules.media_server_profiles import MediaServerProfile


class MediaRuntimeTests(unittest.TestCase):
    def test_configured_refresh_client_preserves_user_and_path_scope(self):
        from app.modules import media_refresh_coordinator as coordinator
        from app.modules.media_server_path_mapping import MediaServerPathMapping
        from app.modules.media_server_profiles import MediaRefreshTarget

        for kind in ("jellyfin", "emby"):
            with self.subTest(kind=kind):
                profile = MediaServerProfile(
                    f"configured:{kind}", kind, kind.title(), "http://media.invalid", "fixture", True, "family",
                )
                target = MediaRefreshTarget(profile, (MediaServerPathMapping("/local", "/remote"),))
                with patch.object(coordinator, "configured_media_refresh_targets", return_value={kind: target}), \
                     patch("requests.Session.get", side_effect=AssertionError("unexpected HTTP")):
                    client = coordinator.MediaRefreshCoordinator._client_for(kind, target.intent())
                    assert client is not None
                    with client:
                        self.assertEqual(client._user_id(), "family")
                        self.assertEqual(client.path_mappings, target.path_mappings)
                        self.assertEqual(client.timeout, 10)

    def test_dashboard_reuses_complete_recent_snapshot_including_empty_results(self):
        for client_type in (JellyfinClient, EmbyClient):
            for recent in ([], [MediaItem(id="movie", name="测试电影", type="Movie")]):
                with self.subTest(client=client_type.__name__, empty=not recent), ExitStack() as stack:
                    client = stack.enter_context(client_type("http://media.test", "fixture"))
                    for method, value in {
                        "_server_identity": ("Test", "Test", "12"),
                        "_user_id": "user-id",
                        "_libraries": [], "_recent_played": [],
                        "_total_items": 7, "_total_plays": 0,
                    }.items():
                        stack.enter_context(patch.object(client_type, method, return_value=value))
                    if client_type is JellyfinClient:
                        stack.enter_context(patch.object(client_type, "_media_counts", return_value={
                            "movie_count": 7, "series_count": 0, "episode_count": 0,
                        }))
                    fetch_recent = stack.enter_context(patch.object(
                        client_type, "_recent_added", side_effect=AssertionError("不得重复查询最近入库"),
                    ))
                    board = client.get_dashboard(recent_added=recent)
                    self.assertTrue(board.online)
                    self.assertEqual(board.total_items, 7)
                    self.assertEqual(board.recent_added, recent)
                    self.assertEqual(board.partial_errors, [])
                    fetch_recent.assert_not_called()

    def test_client_context_manager_closes_underlying_session(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._session = Mock()
        with client as active:
            self.assertIs(active, client)
        client._session.close.assert_called_once_with()

    def test_jellyfin_isolated_dashboard_part_closes_child_client(self):
        parent = JellyfinClient("http://jellyfin.local", "key")
        child = Mock()
        child._libraries.return_value = ["library"]
        with patch("app.clients.jellyfin.JellyfinClient", return_value=child):
            result = parent._isolated_part("_libraries", "user-id")
        self.assertEqual(result, ["library"])
        self.assertEqual(child._cached_user_id, "user-id")
        child.close.assert_called_once_with()

    def test_runtime_ticks_are_converted_to_rounded_minutes(self):
        payload = {"Id": "item", "Name": "示例", "Type": "Movie", "RunTimeTicks": 2_400_000_000}

        jellyfin = JellyfinClient("http://jellyfin.local", "key")._media_item(payload)
        legacy = EmbyClient("http://legacy.local", "token")._media_item(payload)

        self.assertEqual(jellyfin.runtime, 4)
        self.assertEqual(legacy.runtime, 4)

    def test_runtime_half_minute_rounds_up_instead_of_bankers_rounding(self):
        payload = {"Id": "item", "Name": "示例", "Type": "Movie", "RunTimeTicks": 1_500_000_000}
        self.assertEqual(JellyfinClient("http://jellyfin.local", "key")._media_item(payload).runtime, 3)

    def test_missing_runtime_remains_zero(self):
        payload = {"Id": "item", "Name": "示例", "Type": "Movie"}
        self.assertEqual(JellyfinClient("http://jellyfin.local", "key")._media_item(payload).runtime, 0)
        self.assertEqual(EmbyClient("http://legacy.local", "token")._media_item(payload).runtime, 0)


class DashboardMediaCountTests(unittest.TestCase):
    def test_public_counts_preserve_partial_sources_and_real_empty_counts(self):
        profiles = [MediaServerProfile(f"configured:{kind}", kind, kind.title(),
                    f"http://{kind}.invalid", "private-token", True, "configured-viewer")
                    for kind in ("jellyfin", "emby")]
        counts = {"total_items": 7, "movie_count": 2, "series_count": 1, "episode_count": 5}
        for failed, empty in ((None, False), (requests.Timeout("private-token"), False),
                              (RuntimeError("private-token"), False), (None, True)):
            with self.subTest(failed=failed, empty=empty), ExitStack() as stack:
                stack.enter_context(patch("app.services.list_configured_profiles", return_value=profiles))
                returned = dict.fromkeys(counts, 0) if empty else counts
                stack.enter_context(patch.object(JellyfinClient, "get_media_counts", return_value=returned))
                stack.enter_context(patch.object(EmbyClient, "get_media_counts",
                    side_effect=failed, return_value=returned))
                closes = [stack.enter_context(patch.object(cls, "close")) for cls in (JellyfinClient, EmbyClient)]
                # 公共入口只能调用原计数方法，不能额外枚举媒体或请求看板。
                stack.enter_context(patch("requests.Session.get", side_effect=AssertionError("unexpected HTTP")))
                result = services.get_library_counts()
                data = result["data"]
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "partial" if failed else "success")
                self.assertEqual(data["known_counts"], {key: value * (1 if failed else 2) for key, value in returned.items()})
                self.assertEqual(data["counts"], dict.fromkeys(counts) if failed else data["known_counts"])
                self.assertEqual(data["count_scope"], "server_records_sum_not_deduplicated")
                self.assertEqual([row["status"] for row in data["sources"]],
                                 ["success", "unavailable" if failed else "success"])
                self.assertNotIn("private-token", str(result))
                for close in closes:
                    close.assert_called_once()

    def test_public_counts_keep_known_total_when_one_source_lacks_category_counts(self):
        profiles = [MediaServerProfile(f"configured:{kind}", kind, kind.title(),
                    f"http://{kind}.invalid", "private-token", True, "configured-viewer")
                    for kind in ("jellyfin", "emby")]
        calls = []
        def request(client, path, params=None, **_kwargs):
            calls.append((type(client).__name__, path, params))
            if path == "/Items/Counts":
                self.assertEqual(params, {"userId": "configured-viewer"})
                if isinstance(client, EmbyClient):
                    response = requests.Response()
                    response.status_code = 404
                    raise requests.HTTPError("unsupported", response=response)
                return {"MovieCount": 3, "SeriesCount": 0, "EpisodeCount": 7}
            self.assertEqual(path, "/Users/configured-viewer/Items")
            assert params is not None
            self.assertEqual(params["Limit"], 0)
            return {"TotalRecordCount": {"Movie": 3, "Episode": 7}.get(params["IncludeItemTypes"], 0)}
        with patch("app.services.list_configured_profiles", return_value=profiles), \
             patch.object(JellyfinClient, "_request", request), patch.object(EmbyClient, "_request", request):
            result = services.get_library_counts()
        # 每源仅逐类型 total + counts，无 native 额外 HTTP。
        for client_name in ("JellyfinClient", "EmbyClient"):
            paths = [path for name, path, _params in calls if name == client_name]
            self.assertEqual(paths.count("/Items/Counts"), 1)
            self.assertEqual(len(paths), 1 + len(JellyfinClient._PLAYABLE_ITEM_TYPES.split(",")))
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["counts"], {
            "total_items": 20, "movie_count": None, "series_count": None, "episode_count": None,
        })
        self.assertEqual(result["data"]["known_counts"], {
            "total_items": 20, "movie_count": 3, "series_count": 0, "episode_count": 7,
        })
        self.assertEqual([source["status"] for source in result["data"]["sources"]], ["success", "partial"])

    def test_public_library_counts_bind_real_library_and_configured_user(self):
        for cls, kind in ((JellyfinClient, "jellyfin"), (EmbyClient, "emby")):
            for library_id in ("anime-library", "not-this-server"):
                with self.subTest(kind=kind, library_id=library_id), ExitStack() as stack:
                    profile = MediaServerProfile(f"configured:{kind}", kind, kind.title(),
                        "http://media.invalid", "private-token", True, "configured-viewer")
                    stack.enter_context(patch("app.services.list_configured_profiles", return_value=[profile]))
                    calls = []
                    def request(_client, path, params=None, **_kwargs):
                        if path == "/System/Info/Public":
                            return {"ProductName": "Emby"}
                        if path.startswith("/Library/VirtualFolders"):
                            return [{"ItemId": "anime-library", "Name": "动漫", "Locations": ["/private/library"]}]
                        self.assertEqual(path, "/Users/configured-viewer/Items")
                        assert params is not None
                        calls.append((path, params))
                        self.assertEqual(params["ParentId"], "anime-library")
                        self.assertEqual(params["Recursive"], "true")
                        self.assertEqual(params["Limit"], 0)
                        return {"TotalRecordCount": 9 if params["IncludeItemTypes"] == "Series" else 0}
                    stack.enter_context(patch.object(cls, "_request", request))
                    close = stack.enter_context(patch.object(cls, "close"))
                    result = services.get_library_counts(kind, library_id)
                    self.assertEqual(result["status"], "success" if library_id == "anime-library" else "not_found")
                    # 单库统计逐类型各请求一次；未找到的库不发统计请求。
                    self.assertEqual([params["IncludeItemTypes"] for _path, params in calls],
                                     ["Movie", "Episode", "Audio", "MusicVideo", "Book", "Video", "Series"] if library_id == "anime-library" else [])
                    self.assertEqual(result["data"]["library_id"], library_id)
                    self.assertEqual(result["data"]["sources"][0]["user_selection"], "configured")
                    self.assertEqual(result["data"]["counts"]["series_count"], 9 if calls else None)
                    self.assertNotIn("/private/library", str(result))
                    self.assertNotIn("private-token", str(result))
                    close.assert_called_once()

    def test_public_counts_require_explicit_server_for_library_before_client(self):
        with patch("app.services.list_configured_profiles", side_effect=AssertionError("invalid input opened client")):
            for server, library_id in (("invented", ""), ("all", "id"), ("emby", "\n"),
                                       ("emby", "x" * 257), ("emby", None), (False, "")):
                with self.subTest(server=server, library_id=library_id), self.assertRaises(ValueError):
                    Mock(wraps=services.get_library_counts)(server, library_id)

    def test_public_counts_do_not_open_disabled_or_incomplete_sources(self):
        disabled = MediaServerProfile("configured:jellyfin", "jellyfin", "Jellyfin",
                                     "http://private.invalid", "private-token", False)
        incomplete = MediaServerProfile("configured:emby", "emby", "Emby", "", "", True)
        with patch("app.services.list_configured_profiles", return_value=[disabled, incomplete]), \
             patch.object(MediaServerProfile, "create_client", side_effect=AssertionError("not configured")):
            for server in ("all", "jellyfin"):
                result = services.get_library_counts(server)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "not_configured")
                self.assertIsNone(result["data"]["counts"]["total_items"])
        with patch("app.services.list_configured_profiles", return_value=[disabled]):
            self.assertEqual(services.get_library_counts()["data"]["sources"], [])

    def test_library_counts_isolate_failed_and_unreported_partitions(self):
        views = [{"Id": name, "Name": name, "CollectionType": "movies"}
                 for name in ("empty", "offline", "missing", "updated")]
        for client_type in (EmbyClient, JellyfinClient):
            with self.subTest(client=client_type.__name__), client_type("http://fixture", "token") as client:
                client._cached_user_id = "viewer"
                with patch.object(client, "_request", side_effect=[
                    {"Items": views}, {"TotalRecordCount": 0}, requests.HTTPError(),
                    {"Items": []}, {"TotalRecordCount": 12},
                ]):
                    self.assertEqual([(lib.id, lib.count) for lib in client._libraries()],
                                     [("empty", 0), ("offline", None), ("missing", None), ("updated", 12)])

    def test_total_items_counts_only_user_visible_playable_media(self):
        playable = ("Movie", "Episode", "Audio", "MusicVideo", "Book", "Video")
        per_type = {"Movie": 5, "Episode": 11}
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://legacy.local", "token"),
        ):
            with self.subTest(client=type(client).__name__):
                client._cached_user_id = "user-id"
                client._request = Mock(side_effect=lambda _path, *, params: {
                    "TotalRecordCount": per_type.get(params["IncludeItemTypes"], 0),
                })

                self.assertEqual(client._total_items(), 16)
                # 类型互斥，逐类型计数之和即总数；多类型合并计数在 Jellyfin 12 上要数秒。
                self.assertEqual(client._request.call_args_list, [
                    call("/Users/user-id/Items", params={
                        "Recursive": "true", "Limit": 0, "EnableImages": "false", "IncludeItemTypes": item_type,
                    })
                    for item_type in playable
                ])

    def test_jellyfin_media_counts_are_scoped_to_dashboard_user(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._cached_user_id = "user-id"
        client._request = Mock(return_value={
            "MovieCount": 3,
            "SeriesCount": 8,
            "EpisodeCount": 13,
            "ItemCount": 36,
        })

        self.assertEqual(client._media_counts(), {
            "movie_count": 3,
            "series_count": 8,
            "episode_count": 13,
        })
        client._request.assert_called_once_with(
            "/Items/Counts",
            params={"userId": "user-id"},
        )

    def test_emby_temporary_counts_failure_is_not_reported_as_zero(self):
        client = EmbyClient("http://legacy.local", "token")
        client._cached_user_id = "user-id"
        client._total_items = Mock(return_value=3200)
        server_error = requests.Response()
        server_error.status_code = 500
        for failure in (
            requests.Timeout("synthetic timeout"),
            requests.HTTPError("synthetic server error", response=server_error),
        ):
            with self.subTest(failure=type(failure).__name__):
                client._request = Mock(side_effect=failure)
                with self.assertRaises(type(failure)):
                    client.get_media_counts()

    def test_emby_invalid_counts_payload_is_not_reported_as_zero(self):
        client = EmbyClient("http://legacy.local", "token")
        client._cached_user_id = "user-id"
        client._total_items = Mock(return_value=3200)
        client._request = Mock(return_value=[])

        with self.assertRaisesRegex(TypeError, "计数响应无效"):
            client.get_media_counts()

    def test_emby_unsupported_counts_endpoint_keeps_total_only_fallback(self):
        client = EmbyClient("http://legacy.local", "token")
        client._cached_user_id = "user-id"
        client._total_items = Mock(return_value=3200)
        expected = {
            "total_items": 3200,
            "movie_count": None,
            "series_count": None,
            "episode_count": None,
        }
        self.assertEqual(MediaServerClient.get_media_counts(client), expected)
        for status_code in (404, 405, 501):
            with self.subTest(status_code=status_code):
                response = requests.Response()
                response.status_code = status_code
                client._request = Mock(
                    side_effect=requests.HTTPError(
                        "unsupported", response=response
                    )
                )
                self.assertEqual(client.get_media_counts(), expected)
                profile = MediaServerProfile("configured:emby", "emby", "Emby", client.url, "fixture", True)
                with patch("app.services.list_configured_profiles", return_value=[profile]), \
                     patch.object(MediaServerProfile, "create_client", return_value=client):
                    result = services.get_library_counts("emby")
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["data"]["counts"], expected)
                self.assertEqual(result["data"]["known_counts"], expected)
                self.assertEqual(client._request.call_count, 2)

    def test_library_media_counts_are_scoped_to_selected_library_and_user(self):
        expected = {
            "Movie": 0,
            "Series": 9,
            "Episode": 120,
            "Video": 6,
        }
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://legacy.local", "token"),
        ):
            with self.subTest(client=type(client).__name__):
                client._cached_user_id = "user-id"
                calls: list[tuple[str, dict]] = []

                def request(path, params=None, *, timeout=None, _calls=calls):
                    normalized = dict(params or {})
                    _calls.append((path, normalized))
                    return {
                        "TotalRecordCount": expected.get(normalized["IncludeItemTypes"], 0)
                    }

                client._request = request

                self.assertEqual(
                    client.get_library_media_counts("anime-library"),
                    {
                        "total_items": 126,
                        "movie_count": 0,
                        "series_count": 9,
                        "episode_count": 120,
                    },
                )
                # 逐类型计数；电影与单集计数复用于总数，各类型只请求一次。
                self.assertEqual(
                    [params["IncludeItemTypes"] for _path, params in calls],
                    ["Movie", "Episode", "Audio", "MusicVideo", "Book", "Video", "Series"],
                )
                for path, params in calls:
                    self.assertEqual(path, "/Users/user-id/Items")
                    self.assertEqual(params["ParentId"], "anime-library")
                    self.assertEqual(params["Recursive"], "true")
                    self.assertEqual(params["Limit"], 0)
                    self.assertEqual(params["EnableImages"], "false")

    def test_scoped_counts_keep_missing_episode_count_unknown(self):
        for kind, factory in (("jellyfin", JellyfinClient), ("emby", EmbyClient)):
            profile = MediaServerProfile("configured:" + kind, kind, "demo", "http://test.local", "fixture", True)
            with (
                self.subTest(server=kind),
                patch("app.services.list_configured_profiles", return_value=[profile]),
                patch.object(factory, "_user_id", return_value="test"),
                patch.object(factory, "list_virtual_folders", return_value=[{"id": "anime"}]),
                patch.object(factory, "_request", side_effect=lambda _, params: (
                    {"Items": []} if params["IncludeItemTypes"] == "Episode" else {"TotalRecordCount": 0}
                )),
            ):
                result = services.get_library_counts(kind, "anime")
                self.assertEqual(result["status"], "partial")
                expected = {"total_items": None, "movie_count": 0, "series_count": 0, "episode_count": None}
                self.assertEqual(result["data"]["counts"], expected)
                self.assertEqual(result["data"]["known_counts"], expected)

    def test_library_media_counts_reject_invalid_library_id(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        with self.assertRaisesRegex(ValueError, "媒体库标识无效"):
            client.get_library_media_counts("\n")

    def test_media_identity_inventory_pages_without_loading_media_content(self):
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://legacy.local", "token"),
        ):
            with self.subTest(client=type(client).__name__):
                client._cached_user_id = "user-id"
                calls: list[tuple[str, dict, object]] = []

                def request(path, params=None, *, timeout=None, _calls=calls):
                    normalized = dict(params or {})
                    _calls.append((path, normalized, timeout))
                    if normalized["StartIndex"] == 0:
                        return {
                            "TotalRecordCount": 3,
                            "Items": [
                                {
                                    "Name": "记忆碎片",
                                    "ProductionYear": 2000,
                                    "ProviderIds": {"Tmdb": "77"},
                                },
                                {
                                    "Name": "星际穿越",
                                    "ProductionYear": 2014,
                                    "ProviderIds": {},
                                },
                            ],
                        }
                    return {
                        "TotalRecordCount": 3,
                        "Items": [
                            {
                                "Name": "奥本海默",
                                "ProductionYear": 2023,
                                "ProviderIds": {"Tmdb": "872585"},
                            }
                        ],
                    }

                client._request = request
                inventory = client.list_media_identity_inventory(
                    "movie", max_items=10, page_size=2
                )

                self.assertEqual(inventory.total, 3)
                self.assertFalse(inventory.truncated)
                self.assertEqual(inventory.unmapped, 1)
                self.assertEqual(
                    [item.tmdb_id for item in inventory.candidates],
                    ["77", "", "872585"],
                )
                self.assertEqual(len(calls), 2)
                self.assertTrue(
                    all(call[1]["IncludeItemTypes"] == "Movie" for call in calls)
                )
                self.assertTrue(
                    all(call[1]["Fields"] == "ProviderIds,ProductionYear" for call in calls)
                )


class LegacyMediaClientTests(unittest.TestCase):
    def test_identifies_jellyfin_10_compatible_node(self):
        client = EmbyClient("http://legacy.local", "token")
        client._request = Mock(return_value={
            "ServerName": "备用媒体库",
            "ProductName": "Jellyfin Server",
            "Version": "10.11.11",
        })

        name, product, version = client._server_identity()

        self.assertEqual(name, "备用媒体库")
        self.assertEqual(product, "Jellyfin")
        self.assertEqual(version, "10.11.11")
        self.assertEqual(client.product_kind, "jellyfin")

    def test_user_lookup_prefers_authenticated_users_and_falls_back_to_public(self):
        client = EmbyClient("http://legacy.local", "token")
        calls: list[str] = []

        def request(path, params=None, *, timeout=None):
            calls.append(path)
            if path == "/Users":
                raise RuntimeError("legacy endpoint unavailable")
            if path == "/Users/Public":
                return [{"Id": "public-user", "Policy": {"IsAdministrator": True}}]
            raise AssertionError(path)

        client._request = request
        self.assertEqual(client._user_id(), "public-user")
        self.assertEqual(calls, ["/Users", "/Users/Public"])

    def test_date_played_history_and_resume_total_use_distinct_endpoints(self):
        client = EmbyClient("http://legacy.local", "token")
        client._cached_user_id = "user-id"
        calls: list[tuple[str, dict]] = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, params or {}))
            if (params or {}).get("Limit") == 0:
                return {"TotalRecordCount": 9}
            return {"Items": [{
                "Id": "episode", "Name": "第一集", "Type": "Episode",
                "SeriesId": "series", "SeriesName": "测试剧",
                "UserData": {"PlayedPercentage": 42, "LastPlayedDate": "2026-07-28T10:00:00Z"},
            }]}

        client._request = request
        recent = client._recent_played()
        total = client._total_plays()

        self.assertEqual(recent[0].display_name, "测试剧")
        self.assertEqual(recent[0].progress, 42)
        self.assertEqual(total, 9)
        self.assertEqual(calls[0][0], "/Users/user-id/Items")
        self.assertEqual(calls[0][1]["SortBy"], "DatePlayed")
        self.assertEqual(calls[0][1]["EnableUserData"], "true")
        self.assertEqual(calls[1][0], "/Users/user-id/Items/Resume")

    def test_legacy_auth_sends_both_compatible_headers(self):
        client = EmbyClient("http://legacy.local", "token")
        headers = client._headers()
        self.assertEqual(headers["X-Emby-Token"], "token")
        self.assertIn('MediaBrowser Token="token"', headers["Authorization"])


class JellyfinAuthenticationTests(unittest.TestCase):
    def test_requests_keep_api_key_out_of_query_string(self):
        client = JellyfinClient("http://jellyfin.local", "secret-token")
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"Items": []}
        client._session.get = Mock(return_value=response)

        client._request("/Users", {"Limit": 1})

        call = client._session.get.call_args
        self.assertEqual(call.kwargs["params"], {"Limit": 1})
        self.assertNotIn("api_key", call.kwargs["params"])
        self.assertIn('MediaBrowser Token="secret-token"', call.kwargs["headers"]["Authorization"])


class MediaRecommendationInventoryTests(unittest.TestCase):
    def test_recommendation_inventory_pages_and_preserves_user_watch_state(self):
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://emby.local", "token"),
        ):
            with self.subTest(client=type(client).__name__):
                calls: list[tuple[str, dict, object]] = []

                def request(path, params=None, *, timeout=None, _calls=calls):
                    normalized = dict(params or {})
                    _calls.append((path, normalized, timeout))
                    if normalized["StartIndex"] == 0:
                        return {
                            "TotalRecordCount": 3,
                            "Items": [
                                {
                                    "Id": "series-unplayed",
                                    "Name": "男子高中生的日常",
                                    "OriginalTitle": "男子高校生の日常",
                                    "Type": "Series",
                                    "ProductionYear": 2012,
                                    "Overview": "轻松搞笑的校园日常。",
                                    "Genres": ["动画", "喜剧", "动画"],
                                    "Tags": ["搞笑", "无厘头", "搞笑"],
                                    "Studios": [{"Name": "Sunrise"}],
                                    "ProductionLocations": ["日本"],
                                    "CommunityRating": 8.7,
                                    "CriticRating": 91,
                                    "ProviderIds": {"Tmdb": "123"},
                                    "UserData": {
                                        "Played": False,
                                        "PlayCount": 0,
                                        "PlaybackPositionTicks": 0,
                                    },
                                },
                                {
                                    "Id": "movie-started",
                                    "Name": "已开始电影",
                                    "Type": "Movie",
                                    "CommunityRating": "not-a-number",
                                    "CriticRating": 500,
                                    "UserData": {"PlaybackPositionTicks": 1},
                                },
                            ],
                        }
                    return {
                        "TotalRecordCount": 3,
                        "Items": [
                            {
                                "Id": "series-played",
                                "Name": "碧蓝之海",
                                "Type": "Series",
                                "CommunityRating": 8.9,
                                "UserData": {
                                    "Played": False,
                                    "LastPlayedDate": "2026-09-03T10:00:00Z",
                                },
                            }
                        ],
                    }

                client._request = request
                inventory = client.list_recommendation_candidates(
                    "viewer-1",
                    media_type="any",
                    max_items=10,
                    page_size=2,
                )

                self.assertEqual(inventory.total, 3)
                self.assertFalse(inventory.truncated)
                self.assertEqual(len(inventory.candidates), 3)
                first, second, third = inventory.candidates
                self.assertEqual(first.name, "男子高中生的日常")
                self.assertEqual(first.original_title, "男子高校生の日常")
                self.assertEqual(first.genres, ("动画", "喜剧"))
                self.assertEqual(first.tags, ("搞笑", "无厘头"))
                self.assertEqual(first.studios, ("Sunrise",))
                self.assertEqual(first.production_locations, ("日本",))
                self.assertEqual(first.tmdb_id, "123")
                self.assertFalse(first.watched)
                self.assertTrue(second.watched)
                self.assertEqual(second.community_rating, 0)
                self.assertEqual(second.critic_rating, 100)
                self.assertTrue(third.watched)
                self.assertEqual(len(calls), 2)
                for path, params, _timeout in calls:
                    self.assertEqual(path, "/Users/viewer-1/Items")
                    self.assertEqual(params["IncludeItemTypes"], "Movie,Series")
                    self.assertEqual(params["EnableImages"], "false")
                    self.assertEqual(params["EnableUserData"], "true")
                    self.assertIn("Tags", params["Fields"])
                    self.assertIn("UserData", params["Fields"])

    def test_recommendation_inventory_rejects_invalid_user_identifier(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        with self.assertRaises(ValueError):
            client.list_recommendation_candidates("../admin")


class JellyfinPlaybackHistoryTests(unittest.TestCase):
    def test_recent_played_uses_date_played_history_and_filters_unplayed_items(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._cached_user_id = "user-id"
        calls: list[tuple[str, dict]] = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, params or {}))
            if path == "/System/ActivityLog/Entries":
                raise RuntimeError("activity log unavailable")
            return {
                "Items": [
                    {
                        "Id": "partial",
                        "Name": "第二集",
                        "Type": "Episode",
                        "SeriesId": "series",
                        "SeriesName": "测试剧",
                        "IndexNumber": 2,
                        "UserData": {
                            "PlayedPercentage": 42,
                            "LastPlayedDate": "2026-08-03T18:00:00Z",
                        },
                    },
                    {
                        "Id": "completed",
                        "Name": "第一集",
                        "Type": "Episode",
                        "SeriesId": "series",
                        "SeriesName": "测试剧",
                        "IndexNumber": 1,
                        "UserData": {
                            "Played": True,
                            "LastPlayedDate": "2026-08-03T19:00:00Z",
                        },
                    },
                    {
                        "Id": "never-played",
                        "Name": "未播放",
                        "Type": "Movie",
                        "UserData": {},
                    },
                ]
            }

        client._request = request
        recent = client._recent_played()

        self.assertEqual([item.id for item in recent], ["completed", "partial"])
        self.assertEqual(recent[0].progress, 100)
        self.assertEqual(recent[1].progress, 42)
        self.assertEqual(calls[0][0], "/System/ActivityLog/Entries")
        self.assertEqual(calls[1][0], "/Items")
        params = calls[1][1]
        self.assertEqual(params["UserId"], "user-id")
        self.assertEqual(params["SortBy"], "DatePlayed")
        self.assertEqual(params["SortOrder"], "Descending")
        self.assertEqual(params["EnableUserData"], "true")
        self.assertEqual(params["IncludeItemTypes"], "Movie,Episode")

    def test_recent_played_prefers_actual_playback_activity_over_bulk_played_state(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._cached_user_id = "user-id"
        calls: list[tuple[str, dict]] = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, params or {}))
            if path == "/System/ActivityLog/Entries":
                return {
                    "Items": [
                        {
                            "Id": 3,
                            "Type": "VideoPlaybackStopped",
                            "UserId": "user-id",
                            "ItemId": "actual-1",
                            "Date": "2026-08-07T19:00:00Z",
                        },
                        {
                            "Id": 2,
                            "Type": "VideoPlayback",
                            "UserId": "user-id",
                            "ItemId": "actual-1",
                            "Date": "2026-08-07T18:50:00Z",
                        },
                        {
                            "Id": 1,
                            "Type": "VideoPlaybackStopped",
                            "UserId": "user-id",
                            "ItemId": "actual-2",
                            "Date": "2026-08-07T18:00:00Z",
                        },
                        {
                            "Id": 4,
                            "Type": "VideoPlaybackStopped",
                            "UserId": "other-user",
                            "ItemId": "other-item",
                            "Date": "2026-08-07T20:00:00Z",
                        },
                    ]
                }
            if path == "/Items":
                return {
                    "Items": [
                        {
                            "Id": "actual-2",
                            "Name": "第二集",
                            "Type": "Episode",
                            "SeriesId": "series",
                            "SeriesName": "测试剧",
                            "IndexNumber": 2,
                            "UserData": {"Played": True},
                        },
                        {
                            "Id": "actual-1",
                            "Name": "第一集",
                            "Type": "Episode",
                            "SeriesId": "series",
                            "SeriesName": "测试剧",
                            "IndexNumber": 1,
                            "UserData": {"Played": True},
                        },
                    ]
                }
            raise AssertionError(path)

        client._request = request
        recent = client._recent_played(limit=2)

        self.assertEqual([item.id for item in recent], ["actual-1", "actual-2"])
        expected_first = datetime.fromisoformat(
            "2026-08-07T19:00:00+00:00"
        ).astimezone().isoformat(timespec="seconds")
        expected_second = datetime.fromisoformat(
            "2026-08-07T18:00:00+00:00"
        ).astimezone().isoformat(timespec="seconds")
        self.assertEqual(recent[0].last_played, expected_first)
        self.assertEqual(recent[1].last_played, expected_second)
        self.assertEqual([call[0] for call in calls], [
            "/System/ActivityLog/Entries", "/Items",
        ])
        self.assertEqual(calls[1][1]["Ids"], "actual-1,actual-2")

    def test_recent_played_does_not_fall_back_when_activity_log_has_no_playback(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._cached_user_id = "user-id"
        client._request = Mock(return_value={
            "Items": [{"Type": "SessionStarted", "UserId": "user-id"}],
        })

        self.assertEqual(client._recent_played(), [])
        client._request.assert_called_once()

    def test_user_lookup_prefers_administrator_and_caches_result(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._request = Mock(
            return_value=[
                {"Id": "viewer", "Policy": {"IsAdministrator": False}},
                {"Id": "admin", "Policy": {"IsAdministrator": True}},
            ]
        )

        self.assertEqual(client._user_id(), "admin")
        self.assertEqual(client._user_id(), "admin")
        client._request.assert_called_once_with("/Users")


class PartialDashboardTests(unittest.TestCase):
    def test_jellyfin_dashboard_exposes_partial_section_failures(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._server_identity = Mock(return_value=("主节点", "Jellyfin", "12.0.0"))
        client._user_id = Mock(return_value="user-id")

        def isolated(method_name, user_id):
            if method_name == "_libraries":
                raise RuntimeError("library timeout")
            return {
                "_recent_added": [],
                "_recent_played": [],
                "_total_items": 16,
                "_media_counts": {
                    "movie_count": 3,
                    "series_count": 8,
                    "episode_count": 13,
                },
                "_total_plays": 5,
            }[method_name]

        client._isolated_part = isolated
        board = client.get_dashboard()

        self.assertTrue(board.online)
        self.assertEqual(board.server_product, "Jellyfin")
        self.assertEqual(board.server_version, "12.0.0")
        self.assertEqual(board.total_items, 16)
        self.assertEqual(
            (board.movie_count, board.series_count, board.episode_count),
            (3, 8, 13),
        )
        self.assertEqual(board.partial_errors, ["libraries"])


if __name__ == "__main__":
    unittest.main()


class ExplicitContinueWatchingTests(unittest.TestCase):
    def _assert_explicit_resume_contract(self, client) -> None:
        calls = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, dict(params or {})))
            return {
                "Items": [{
                    "Id": "item-1",
                    "Name": "第 7 集",
                    "SeriesName": "示例动画",
                    "Type": "Episode",
                    "ParentIndexNumber": 2,
                    "IndexNumber": 7,
                    "UserData": {"PlayedPercentage": 37.5},
                }]
            }

        client._request = request
        client._user_id = Mock(side_effect=AssertionError("不得回退枚举管理员用户"))
        items = client.continue_watching("explicit-user", limit=5)
        self.assertEqual(calls[0][0], "/Users/explicit-user/Items/Resume")
        self.assertEqual(calls[0][1]["Limit"], 5)
        self.assertEqual(items[0].display_name, "示例动画")
        self.assertEqual(items[0].progress, 37.5)
        client._user_id.assert_not_called()

    def test_jellyfin_uses_only_explicit_user(self):
        self._assert_explicit_resume_contract(
            JellyfinClient("http://jellyfin.local", "key")
        )

    def test_emby_uses_only_explicit_user(self):
        self._assert_explicit_resume_contract(
            EmbyClient("http://emby.local", "token")
        )

    def test_explicit_user_rejects_path_like_identifiers(self):
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://emby.local", "token"),
        ):
            for invalid in ("../admin", "user?admin=true", "user#fragment", "user%2fadmin"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    client.continue_watching(invalid)


class ExplicitPlaybackHistoryTests(unittest.TestCase):
    def _assert_explicit_history_contract(self, client):
        calls = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, dict(params or {})))
            if path == "/System/ActivityLog/Entries":
                return {
                    "Items": [{
                        "Type": "VideoPlaybackStopped",
                        "UserId": "explicit-user",
                        "ItemId": "item-1",
                        "Date": "2026-09-03T10:00:00Z",
                    }]
                }
            return {
                "Items": [{
                    "Id": "item-1",
                    "Name": "第 7 集",
                    "SeriesName": "示例动画",
                    "Type": "Episode",
                    "ParentIndexNumber": 2,
                    "IndexNumber": 7,
                    "Genres": ["动画", "奇幻"],
                    "UserData": {
                        "LastPlayedDate": "2026-09-03T10:00:00Z",
                        "PlayedPercentage": 37.5,
                    },
                }]
            }

        client._request = request
        client._user_id = Mock(side_effect=AssertionError("不得回退枚举管理员用户"))
        items = client.recently_played("explicit-user", limit=5)
        self.assertEqual(items[0].display_name, "示例动画")
        self.assertEqual(items[0].genres, ("动画", "奇幻"))
        client._user_id.assert_not_called()
        return calls

    def test_jellyfin_uses_explicit_user_for_activity_history(self):
        calls = self._assert_explicit_history_contract(
            JellyfinClient("http://jellyfin.local", "key")
        )
        assert calls is not None
        self.assertEqual(calls[0][0], "/System/ActivityLog/Entries")
        self.assertEqual(calls[1][1]["UserId"], "explicit-user")

    def test_emby_uses_explicit_user_for_date_played_history(self):
        calls = self._assert_explicit_history_contract(
            EmbyClient("http://emby.local", "token")
        )
        assert calls is not None
        self.assertEqual(calls[0][0], "/Users/explicit-user/Items")
        self.assertEqual(calls[0][1]["SortBy"], "DatePlayed")
        self.assertNotIn("Resume", calls[0][0])

    def test_explicit_history_rejects_path_like_identifiers(self):
        for client in (
            JellyfinClient("http://jellyfin.local", "key"),
            EmbyClient("http://emby.local", "token"),
        ):
            for invalid in ("../admin", "user?admin=true", "user#fragment", "user%2fadmin"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    client.recently_played(invalid)


class PlaybackHistoryGenreEnrichmentTests(unittest.TestCase):
    def _assert_series_genres_are_enriched(self, client, expected_path: str) -> None:
        calls: list[tuple[str, dict]] = []

        def request(path, params=None, *, timeout=None):
            calls.append((path, dict(params or {})))
            return {
                "Items": [
                    {
                        "Id": "series-1",
                        "Type": "Series",
                        "Name": "示例动画",
                        "Genres": ["动画", "奇幻", "动画"],
                    }
                ]
            }

        client._request = request
        items = [
            MediaItem(
                id="episode-1",
                name="第 1 集",
                type="Episode",
                series_id="series-1",
                series_name="示例动画",
            ),
            MediaItem(
                id="episode-2",
                name="第 2 集",
                type="Episode",
                series_id="series-1",
                series_name="示例动画",
            ),
            MediaItem(
                id="movie-1",
                name="示例电影",
                type="Movie",
                genres=("科幻",),
            ),
        ]

        enriched = client.enrich_media_genres("explicit-user", items)

        self.assertIs(enriched, items)
        self.assertEqual(items[0].genres, ("动画", "奇幻"))
        self.assertEqual(items[1].genres, ("动画", "奇幻"))
        self.assertEqual(items[2].genres, ("科幻",))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], expected_path)
        self.assertEqual(calls[0][1]["Ids"], "series-1")
        self.assertEqual(calls[0][1]["Fields"], "Genres")

    def test_jellyfin_enriches_episode_genres_from_series(self):
        self._assert_series_genres_are_enriched(
            JellyfinClient("http://jellyfin.local", "key"),
            "/Items",
        )

    def test_emby_enriches_episode_genres_from_series(self):
        self._assert_series_genres_are_enriched(
            EmbyClient("http://emby.local", "token"),
            "/Users/explicit-user/Items",
        )

    def test_enrichment_failure_preserves_history(self):
        client = JellyfinClient("http://jellyfin.local", "key")
        client._request = Mock(side_effect=RuntimeError("temporary upstream failure"))
        items = [
            MediaItem(
                id="episode-1",
                name="第 1 集",
                type="Episode",
                series_id="series-1",
            )
        ]

        self.assertIs(client.enrich_media_genres("explicit-user", items), items)
        self.assertEqual(items[0].genres, ())
