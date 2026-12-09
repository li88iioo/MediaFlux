from __future__ import annotations

import io
import json
import unittest
from http.client import IncompleteRead
from unittest.mock import patch

from app.cli import main
from app.modules.update_check import UpdateCheckError, check_for_updates
from app.version import BuildInfo


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self.payload = json.dumps(payload).encode()
        self.headers = {"Content-Length": str(len(self.payload))}

    def __enter__(self):
        self.body = io.BytesIO(self.payload)
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit: int = -1) -> bytes:
        return self.body.read(limit)


def build(version: str = "1.2.3", package: str = "docker") -> BuildInfo:
    return BuildInfo("MediaFlux", version, "abc", "now", "3.12", "Linux", package)


class UpdateCheckTests(unittest.TestCase):
    def test_selects_newer_stable_release_and_matching_asset(self) -> None:
        payload = [
            {
                "tag_name": "v1.3.0-beta.1", "draft": False, "prerelease": True,
                "html_url": "https://github.com/li88iioo/MediaFlux/releases/tag/v1.3.0-beta.1",
                "assets": [],
            },
            {
                "tag_name": "v1.2.4", "draft": False, "prerelease": False,
                "published_at": "2026-08-09T00:00:00Z",
                "html_url": "https://github.com/li88iioo/MediaFlux/releases/tag/v1.2.4",
                "assets": [{
                    "name": "MediaFlux-1.2.4-source.tar.gz",
                    "browser_download_url": "https://github.com/li88iioo/MediaFlux/releases/download/v1.2.4/MediaFlux-1.2.4-source.tar.gz",
                }],
            },
        ]
        result = check_for_updates(
            build=build(), opener=lambda *_a, **_k: FakeResponse(payload)
        )
        self.assertTrue(result.update_available)
        self.assertEqual(result.latest_version, "1.2.4")
        self.assertEqual(result.recommended_asset_name, "MediaFlux-1.2.4-source.tar.gz")

    def test_stable_release_after_full_page_of_prereleases(self) -> None:
        urls = []

        def open_page(request, **kwargs):
            urls.append(request.full_url)
            if len(urls) == 1:
                page = FakeResponse([{"tag_name": f"v2.0.0-beta.{i}", "prerelease": True} for i in range(20)])
                page.headers["Link"] = f'<{request.full_url}&page=2>; rel="next"'
                return page
            return FakeResponse([{"tag_name": "v1.3.0"}])

        result = check_for_updates(build=build(), opener=open_page)
        self.assertEqual(urls[1:], [urls[0] + "&page=2"])
        self.assertTrue(result.update_available)
        self.assertEqual(result.latest_version, "1.3.0")

    def test_backport_on_first_page_does_not_hide_newer_stable_release(self) -> None:
        first = FakeResponse([{"tag_name": "v1.4.1"}])
        first.headers["Link"] = '<page2>; rel="next"'
        responses = iter((first, FakeResponse([{"tag_name": "v2.0.0"}])))
        result = check_for_updates(build=build("1.5.0"), opener=lambda *_a, **_k: next(responses))
        self.assertTrue(result.update_available)
        self.assertEqual(result.latest_version, "2.0.0")

    def test_page_cap_with_unseen_releases_reports_incomplete_check(self) -> None:
        page = FakeResponse([{"tag_name": "v1.4.1"}])
        page.headers["Link"] = '<page>; rel="next"'
        with self.assertRaisesRegex(UpdateCheckError, "无法确定最新版本"):
            check_for_updates(build=build("1.5.0"), opener=lambda *_a, **_k: page)

    def test_pagination_observes_the_original_timeout(self) -> None:
        first = FakeResponse([{"tag_name": "v2.0.0-beta.1", "prerelease": True}])
        first.headers["Link"] = '<page2>; rel="next"'
        clock = [10.0]

        def page_finished(*_args):
            clock[0] = 16.0

        with patch("app.modules.update_check.monotonic", side_effect=lambda: clock[0]), patch.object(
            FakeResponse, "__exit__", side_effect=page_finished,
        ), self.assertRaisesRegex(UpdateCheckError, "超时"):
            check_for_updates(build=build(), timeout=5.0, opener=lambda *a, **k: first)

    def test_last_page_body_cannot_extend_the_original_deadline(self) -> None:
        response = FakeResponse([{"tag_name": "v1.3.0"}])
        chunks = iter((response.payload[:1], response.payload[1:]))
        clock = [10.0]

        def receive(_limit: int) -> bytes:
            clock[0] += 0.6
            return next(chunks)

        with patch.object(response, "read1", side_effect=receive, create=True), patch(
            "app.modules.update_check.monotonic", side_effect=lambda: clock[0],
        ), self.assertRaisesRegex(UpdateCheckError, "超时"):
            check_for_updates(build=build(), timeout=1.0, opener=lambda *_a, **_k: response)

    def test_prerelease_is_opt_in_and_stable_beats_older_prerelease(self) -> None:
        payload = [
            {"tag_name": "v2.0.0-beta.1", "draft": False, "prerelease": True, "assets": []},
            {"tag_name": "v1.9.9", "draft": False, "prerelease": False, "assets": []},
        ]
        stable = check_for_updates(build=build("1.9.8"), opener=lambda *_a, **_k: FakeResponse(payload))
        preview = check_for_updates(
            build=build("1.9.8"), include_prerelease=True,
            opener=lambda *_a, **_k: FakeResponse(payload),
        )
        self.assertEqual(stable.latest_version, "1.9.9")
        self.assertEqual(preview.latest_version, "2.0.0-beta.1")

    def test_update_channels_follow_release_tag_precedence(self) -> None:
        payload = [
            {"tag_name": "v3.0.0-01", "prerelease": True},
            {"tag_name": "v2.0.0-RC.1", "prerelease": False},
            {"tag_name": "v2.0.0-rc.1", "prerelease": False},
            {"tag_name": "v1.9.9+build-test", "prerelease": False},
        ]
        for previews, expected in ((False, "1.9.9+build-test"), (True, "2.0.0-rc.1")):
            with self.subTest(previews=previews):
                result = check_for_updates(
                    build=build("2.0.0-RC.1"), include_prerelease=previews,
                    opener=lambda *_a, **_k: FakeResponse(payload),
                )
                self.assertEqual(result.latest_version, expected)
                self.assertEqual(result.prerelease, previews)
                self.assertEqual(result.update_available, previews)

    def test_stable_release_sorts_after_same_core_prerelease(self) -> None:
        payload = [
            {"tag_name": "v2.0.0-beta.2", "draft": False, "prerelease": True, "assets": []},
            {"tag_name": "v2.0.0", "draft": False, "prerelease": False, "assets": []},
        ]
        result = check_for_updates(
            build=build("2.0.0-beta.1"), include_prerelease=True,
            opener=lambda *_a, **_k: FakeResponse(payload),
        )
        self.assertEqual(result.latest_version, "2.0.0")
        self.assertTrue(result.update_available)

    def test_rejects_invalid_or_oversized_response(self) -> None:
        with self.assertRaises(UpdateCheckError):
            check_for_updates(build=build(), opener=lambda *_a, **_k: FakeResponse({"bad": True}))
        response = FakeResponse([])
        response.headers["Content-Length"] = str(1024 * 1024 + 1)
        with self.assertRaises(UpdateCheckError):
            check_for_updates(build=build(), opener=lambda *_a, **_k: response)

        with patch.object(FakeResponse, "read", side_effect=IncompleteRead(b"[")), self.assertRaises(UpdateCheckError):
            check_for_updates(build=build(), opener=lambda *_a, **_k: FakeResponse([]))

    def test_cli_json_output(self) -> None:
        result = type("Result", (), {"as_dict": lambda self: {
            "current_version": "1.2.3", "latest_version": "1.2.4", "update_available": True
        }})()
        output = io.StringIO()
        with patch("app.modules.update_check.check_for_updates", return_value=result), patch("sys.stdout", output):
            self.assertEqual(main(["update", "check", "--json"]), 0)
        self.assertTrue(json.loads(output.getvalue())["update_available"])


if __name__ == "__main__":
    unittest.main()
