"""RSS 来源换手、准备失败和同条目补附件的实际投递回归。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

import pytest

from app import database as db
from app.indexers import downloads
from app.modules import download_dispatcher, rss, rss_delivery, rss_subscriptions
from app.repositories import rss as repo
from tests.support import isolated_test_database


OLD = "https://rss-handoff.invalid/old.xml"
NEW = "https://rss-handoff.invalid/new.xml"
SEED = "https://rss-handoff.invalid/show.torrent"
MAGNET = "magnet:?xt=urn:btih:" + "7" * 40
ALTERNATIVE = "magnet:?xt=urn:btih:" + "8" * 40


def feed(url: str | None = None) -> bytes:
    enclosure = f'<enclosure url={quoteattr(url)} type="application/x-bittorrent"/>' if url else ""
    return (f'<rss version="2.0"><channel><title>Fixture</title><item>'
            f'<title>Offline S01E01</title><guid isPermaLink="false">episode-one</guid>{enclosure}'
            f'</item></channel></rss>').encode()


def edit(subscription_id, **fields):
    result = rss_subscriptions.apply_change("update", {"subscription_id": subscription_id, **fields})
    assert result["ok"] and result["data"]["verified"], result


def request_count():
    with db.get_conn() as conn:
        return conn.execute("SELECT count(*) FROM download_requests").fetchone()[0]


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    with isolated_test_database("rss-feed-handoff.sqlite3"):
        sources = {url: tmp_path / name for url, name in ((OLD, "old.xml"), (NEW, "new.xml"))}
        sources[OLD].write_bytes(feed(MAGNET))
        sources[NEW].write_bytes(b'<rss version="2.0"><channel><title>Empty</title></channel></rss>')
        submitted = []

        def fetch(url, **_kwargs):
            return sources[url].read_bytes(), {}

        def qb(row, **options):
            submitted.append(("qb", row["source_value"], options["save_path"]))
            return {"ok": True, "task_id": download_dispatcher.torrent_identity(row) or "d" * 40}

        def cloud(row, **options):
            submitted.append(("guangya", row["source_value"], ""))
            return {"ok": True, "task_id": "fixture-cloud"}

        monkeypatch.setenv("QB_URL", "http://rss-handoff.invalid")
        monkeypatch.setattr(rss, "_fetch_rss_payload", fetch)
        monkeypatch.setattr(rss_subscriptions, "wake_rss_scheduler", lambda: None)
        monkeypatch.setattr(download_dispatcher, "_submit_qb", qb)
        monkeypatch.setattr(download_dispatcher, "_submit_guangya", cloud)
        monkeypatch.setattr("app.modules.download_tracker.get_download_tracker", lambda: None)
        yield SimpleNamespace(sources=sources, submitted=submitted, engine=rss.RSSEngine())


@pytest.mark.parametrize("restart", [False, True], ids=["live-release", "startup-recovery"])
def test_removed_feed_claim_stays_out_of_new_batch(handoff, monkeypatch, restart):
    sid = repo.add_rss_subscription("Offline RSS", OLD, action="download", download_method="qb", qb_save_path="/original")
    real_prepare = downloads.prepare_download_input

    class Interrupted(BaseException):
        pass

    def switch_source(item, target):
        entry, = repo.list_rss_entries(sub_id=sid).items
        assert entry["status"] == "submitting"
        edit(sid, urls=NEW)
        if restart:
            raise Interrupted
        return real_prepare(item, target)

    with monkeypatch.context() as stage:
        stage.setattr(downloads, "prepare_download_input", switch_source)
        if restart:
            with pytest.raises(Interrupted):
                handoff.engine.auto_download(sid)
            db.init_db()
        else:
            outcome = handoff.engine.auto_download(sid)
            assert outcome["cancelled"] and outcome["failed"] == outcome["downloaded"] == 0

    entry, = repo.list_rss_entries(sub_id=sid).items
    assert (entry["status"], entry["skip_reason"], entry["download_request_id"]) == ("skipped", "订阅来源已移除", None)
    assert repo.list_rss_entries(sub_id=sid, status="pending").total == 0
    preview, proof = rss_delivery.prepare("download", {"subscription_id": sid})
    assert preview["status"] == "no_changes"
    assert rss_delivery.execute("download", {"subscription_id": sid}, proof)["status"] == "no_changes"
    receipt = handoff.engine.download(entry["id"])
    assert (receipt["status"], receipt["skip_reason"]) == ("skipped", "订阅来源已移除")
    batch = handoff.engine.download_many([entry["id"]])
    assert (batch["skipped_count"], batch["existing_count"], batch["success_count"]) == (1, 0, 0)
    assert not handoff.submitted and request_count() == 0

    assert repo.update_rss_entries_processed([entry["id"]], False) == 1
    assert handoff.engine.auto_download(sid)["downloaded"] == 0
    receipt = handoff.engine.download(entry["id"])
    assert receipt["ok"] and receipt["request_id"] and request_count() == 1
    assert handoff.submitted == [("qb", MAGNET, "/original")]


@pytest.mark.parametrize("changed", [False, True], ids=["same-rules-cooldown", "new-target-can-claim"])
def test_seed_timeout_only_fails_the_current_automatic_rule(handoff, monkeypatch, changed):
    handoff.sources[OLD].write_bytes(feed(SEED))
    sid = repo.add_rss_subscription("Offline RSS", OLD, action="download", download_method="guangya")
    fetch = rss._fetch_rss_payload

    def fail_seed(url, **options):
        if url != SEED:
            return fetch(url, **options)
        entry, = repo.list_rss_entries(sub_id=sid).items
        assert entry["status"] == "submitting" and request_count() == 0
        if changed:
            edit(sid, download_method="qb", qb_save_path="/new")
            assert handoff.engine.auto_download(sid)["downloaded"] == 0
        raise TimeoutError("offline fixture")

    with monkeypatch.context() as stage:
        stage.setattr(rss, "_fetch_rss_payload", fail_seed)
        first = handoff.engine.auto_download(sid)
    entry, = repo.list_rss_entries(sub_id=sid).items
    assert not handoff.submitted and request_count() == 0
    if changed:
        assert first["cancelled"] and first["failed"] == 0 and entry["status"] == "pending"
        assert handoff.engine.auto_download(sid)["downloaded"] == 1
        assert handoff.submitted == [("qb", SEED, "/new")] and request_count() == 1
        assert handoff.engine.auto_download(sid)["downloaded"] == 0
    else:
        assert first["failed"] == 1
        assert (entry["status"], entry["failure_code"]) == ("failed", "torrent_fetch_timeout")
        assert handoff.engine.download(entry["id"])["retry_reason"] == "cooldown"


@pytest.mark.parametrize("initial", ["pending", "failed", "manual-skip", "has-link"])
def test_same_source_can_complete_only_an_unconsumed_missing_link(handoff, initial):
    handoff.sources[OLD].write_bytes(feed(MAGNET if initial == "has-link" else None))
    sid = repo.add_rss_subscription("Offline RSS", f"{OLD}\n{NEW}", action="download", download_method="qb")
    assert handoff.engine.refresh(sid)["new"] == 1
    entry, = repo.list_rss_entries(sub_id=sid).items
    if initial == "failed":
        assert handoff.engine.auto_download(sid)["failed"] == 1
    elif initial == "manual-skip":
        assert repo.update_rss_entries_processed([entry["id"]], True) == 1

    # 相同 GUID 出现在另一源时是另一条记录。
    handoff.sources[NEW].write_bytes(feed(MAGNET))
    assert handoff.engine.refresh(sid)["new"] == 1
    original = repo.get_rss_entry(entry["id"])
    assert original is not None and original["payload"] == entry["payload"]
    handoff.sources[NEW].write_bytes(b'<rss version="2.0"><channel><title>Empty</title></channel></rss>')
    edit(sid, urls=OLD)

    handoff.sources[OLD].write_bytes(feed(ALTERNATIVE))
    outcome = handoff.engine.auto_download(sid)
    assert outcome["refresh"]["new"] == 0
    stored = repo.get_rss_entry(entry["id"])
    assert stored is not None
    if initial == "manual-skip":
        assert stored["status"] == "skipped" and stored["payload"] == entry["payload"]
        assert outcome["downloaded"] == request_count() == 0 and not handoff.submitted
    else:
        expected = MAGNET if initial == "has-link" else ALTERNATIVE
        assert stored["status"] == "downloaded" and stored["failure_code"] == ""
        assert json.loads(stored["payload"])["torrent_url"] == expected
        assert outcome["downloaded"] == request_count() == len(handoff.submitted) == 1
        assert handoff.submitted[0][1] == expected
        assert stored["download_request_id"]
    assert handoff.engine.auto_download(sid)["downloaded"] == 0
