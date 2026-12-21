"""本轮本地探测预算与缓存恢复；不启动 ffprobe/真实外部连接。"""

from __future__ import annotations

import tests  # noqa: F401
import json
import subprocess
from unittest.mock import patch

import pytest

from app.modules import media_probe as probe
from tests.support import isolated_test_database


@pytest.fixture(autouse=True)
def no_network():
    with (
        patch(
            "socket.socket.connect",
            side_effect=AssertionError("real network forbidden"),
        ),
        patch(
            "socket.create_connection",
            side_effect=AssertionError("real network forbidden"),
        ),
    ):
        yield


@pytest.mark.parametrize(("name", "dynamic_range", "dovi"), [
    ("DV-436-LTX.mp4", "", None),
    ("DV-436C2.mp4", "", None),
    ("DV-1234C-LTX.mp4", "", None),
    ("incoming/DV-436-LTX/clip.HDR10.mkv", "HDR10", False),
    ("DV-436.DV.1080p60.mkv", "DoVi", True),
    ("DV-436-LTX/clip.DV.1920x1080.mkv", "DoVi", True),
    ("DV-436-LTX/clip.DoVi.mkv", "DoVi", True),
    ("DV-436-LTX/clip.DV-1080p60.mkv", "DoVi", True),
    ("Feature.DoViP7.mkv", "DoVi", True),
    ("DV-436-LTX/clip.DoVi.P8.mkv", "DoVi", True),
])
def test_catalog_number_is_excluded_from_dolby_vision_release_evidence(
    name, dynamic_range, dovi,
):
    from app.modules.media_variant import classify_variant

    profile = probe.infer_media_profile(name)
    assert profile.dynamic_range == dynamic_range
    assert profile.dolby_vision is (True if dovi else None)
    assert classify_variant(name).dolby_vision is dovi
    claims = probe.release_dynamic_range_evidence(name)
    assert claims["dynamic_range"] == (dynamic_range or None)
    assert claims["stream_verified"] is False


def test_ffprobe_dolby_vision_stream_evidence_survives_catalog_number_disambiguation():
    video: dict[str, object] = {
        "codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080,
    }
    source_hint = "DV-436-LTX/DV-436.mp4"
    profile = probe.parse_ffprobe_payload({"streams": [video]}, source_hint=source_hint)
    assert profile.dolby_vision is None
    assert profile.render() == "1080p.H.265"

    video["side_data_list"] = [{"side_data_type": "DOVI configuration record", "dv_profile": 8}]
    profile = probe.parse_ffprobe_payload({"streams": [video]}, source_hint=source_hint)
    assert profile.dolby_vision is True
    assert profile.render() == "1080p.DoVi P8.H.265"


@pytest.mark.parametrize("remaining_at_timeout", [0.0, 0.001])
def test_local_budget_timeout_does_not_suppress_next_task(
    tmp_path, remaining_at_timeout
):
    with isolated_test_database():
        video = tmp_path / "Film.mkv"
        video.write_bytes(b"local-media-fixture")
        stat = video.stat()
        snapshot = dict(
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            device=stat.st_dev,
            inode=stat.st_ino,
        )
        clock = [100.0]
        with patch.object(probe.time, "monotonic", side_effect=lambda: clock[0]):
            budget = probe.ProbeBudget(attempts=24, max_seconds=20)

            def budget_timeout(executable, path, timeout):
                assert timeout == 20
                clock[0] = 120.0 - remaining_at_timeout
                raise subprocess.TimeoutExpired("fake-ffprobe", timeout)

            with patch.object(probe, "_run_ffprobe", side_effect=budget_timeout):
                assert (
                    probe.probe_local_media_profile(video, **snapshot, budget=budget)
                    is None
                )
            assert budget.timeouts == 1
            payload = json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "width": 1920,
                            "height": 1080,
                        }
                    ]
                }
            )
            with patch.object(
                probe,
                "_run_ffprobe",
                return_value=subprocess.CompletedProcess([], 0, payload, ""),
            ) as ffprobe:
                profile = probe.probe_local_media_profile(
                    video, **snapshot, budget=probe.ProbeBudget(max_seconds=20)
                )
                assert profile is not None, "总任务预算耗尽不能让健康文件负缓存 300 秒"
                assert profile.resolution == "1080p"
                assert ffprobe.call_count == 1
                assert probe.probe_local_media_profile(video, **snapshot) == profile
                assert ffprobe.call_count == 1, "恢复后再次调用应复用真实数据库缓存"


def test_actual_file_timeout_keeps_failure_backoff(tmp_path):
    with isolated_test_database():
        video = tmp_path / "Slow.mkv"
        video.write_bytes(b"slow-file")
        stat = video.stat()
        kwargs = dict(
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            device=stat.st_dev,
            inode=stat.st_ino,
        )
        with patch.object(
            probe, "_run_ffprobe", side_effect=subprocess.TimeoutExpired("fake", 30)
        ) as ffprobe:
            assert (
                probe.probe_local_media_profile(
                    video, **kwargs, budget=probe.ProbeBudget(max_seconds=100)
                )
                is None
            )
            assert probe.probe_local_media_profile(video, **kwargs) is None
            assert ffprobe.call_count == 1
