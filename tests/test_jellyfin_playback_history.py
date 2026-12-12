"""最近播放首页不可用时保留 DatePlayed 回退的完整性边界。"""
import json
from urllib.parse import urlsplit

import pytest
import requests

from app import sdk
from app.modules import media_library
from app.modules.media_server_profiles import MediaServerProfile
from tests.support import isolated_test_database


@pytest.mark.parametrize(
    "activity_status,fallback_items,partial",
    [(503, [], True), (503, ["fallback"], True), (404, [], False),
     (405, ["fallback"], False), (501, [], False)],
)
def test_jellyfin_first_activity_failure_distinguishes_outage_from_unsupported(
    monkeypatch, activity_status, fallback_items, partial,
):
    profile = MediaServerProfile(
        "configured:jellyfin", "jellyfin", "Fixture", "http://jellyfin.invalid", "fixture-token", True, "viewer",
    )
    state = {"activity": 200}
    calls = []

    def get(_session, url, *, params, **_kwargs):
        path = urlsplit(url).path
        calls.append((path, params))
        response = requests.Response()
        response.status_code = 200
        if path == "/System/ActivityLog/Entries":
            response.status_code = state["activity"]
            items = [{"UserId": "viewer", "Type": "VideoPlaybackStopped", "ItemId": "unfinished"}]
        else:
            assert path == "/Items" and params["UserId"] == "viewer"
            ids = fallback_items if params.get("SortBy") == "DatePlayed" else [params["Ids"]]
            items = [
                {"Id": item_id, "Type": "Movie", "Name": item_id,
                 "UserData": {"LastPlayedDate": "2026-12-12T03:00:03Z", "PlayedPercentage": 23.0}}
                for item_id in ids
            ]
        response._content = json.dumps({"Items": items, "TotalRecordCount": len(items)}).encode()
        return response

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(media_library, "list_configured_profiles", lambda: [profile])
    with isolated_test_database():
        baseline = sdk.library.history(server="jellyfin", limit=3)
        state["activity"] = activity_status
        calls.clear()
        result = sdk.library.history(server="jellyfin", limit=3)
        assert [path for path, _ in calls] == ["/System/ActivityLog/Entries", "/Items"]
        assert calls[-1][1]["SortBy"] == "DatePlayed"
        state["activity"] = 200
        recovered = sdk.library.history(server="jellyfin", limit=3)
    assert [row["id"] for row in baseline["items"]] == [row["id"] for row in recovered["items"]] == ["unfinished"]
    assert [row["id"] for row in result["items"]] == fallback_items
    assert result["status"] == ("partial" if partial else "success" if fallback_items else "empty")
    assert result["partial"] is partial
