"""个人追更日历使用真实 SQLite 事实和隔离数据。"""
from __future__ import annotations

import socket
from contextlib import contextmanager

import pytest

from app import database as db
from app.modules.media_identity import build_media_key
from app.repositories import subscription_calendar
from tests.support import isolated_test_database

_START = "2026-12-20"
_END = "2026-12-21"
_STAMP = "2026-12-20 09:00:00"


@pytest.fixture(autouse=True)
def offline_database(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("本地追更日历禁止网络请求")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    with isolated_test_database():
        yield


def _subscription(conn, tmdb_id, *, media_type="tv", enabled=True, deleted=False):
    return conn.execute(
        "INSERT INTO media_subscriptions(tmdb_id,external_id,media_type,title,year,poster_key,enabled,"
        "monitor_mode,seasons_json,include_specials,deleted_at,created_at,updated_at) "
        "VALUES(?,?,?,'追更剧集','2024','/poster.jpg',?,'selected','[0,2]',1,?,?,?) RETURNING id",
        (tmdb_id, tmdb_id, media_type, enabled, _STAMP if deleted else None, _STAMP, _STAMP),
    ).fetchone()[0]


def _watch(conn, provider, external_id, tmdb_id, *, confirmed=1, media_type="tv", poster="poster.jpg"):
    watch_id = conn.execute(
        "INSERT INTO media_watchlist(provider,external_id,media_type,title,year,poster_key,created_at) "
        "VALUES(?,?,?,'收藏剧集','2024',?,?) RETURNING id",
        (provider, external_id, media_type, poster, _STAMP),
    ).fetchone()[0]
    if tmdb_id is not None:
        conn.execute(
            "INSERT INTO media_external_ids(provider,external_id,media_type,tmdb_id,confirmed,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (provider, external_id, media_type, tmdb_id, confirmed, _STAMP),
        )
    return watch_id


def _rule(conn, name, *, tmdb_id=None, default_season=1, enabled=True):
    rule_id = conn.execute(
        "INSERT INTO rss_items(name,enabled,urls,created_at,updated_at) "
        "VALUES(?,?,'https://example.invalid/feed?token=fixture-rule-secret',?,?) RETURNING id",
        (name, enabled, _STAMP, _STAMP),
    ).fetchone()[0]
    if tmdb_id is not None:
        conn.execute(
            "INSERT INTO rss_media_bindings(rss_item_id,tmdb_id,default_season,created_at,updated_at) VALUES(?,?,?,?,?)",
            (rule_id, tmdb_id, default_season, _STAMP, _STAMP),
        )
    return rule_id


def _entry(conn, rule_id, date_text, *, title="发布标题", identity=None, key=None, status="pending", target="", request_id=None):
    entry_id = conn.execute(
        "INSERT INTO rss_entries(rss_item_id,title,pub_date,status,download_backend,download_request_id,"
        "download_request_key,payload,created_at) "
        "VALUES(?,?,?,?,?,?,'legacy-key','https://example.invalid/?token=fixture-entry-secret',?) RETURNING id",
        (rule_id, title, date_text, status, target, request_id, _STAMP),
    ).fetchone()[0]
    if identity is not None:
        tmdb_id, season, episode = identity
        if key is None:
            key = build_media_key(tmdb_id, "tv", season, episode) if episode is not None else ""
        conn.execute(
            "INSERT INTO rss_entry_media(rss_entry_id,media_key,tmdb_id,season,episode,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (entry_id, key, tmdb_id, season, episode, _STAMP, _STAMP),
        )
    return entry_id


def test_catalog_sources_preserve_membership_with_only_safe_fields():
    with db.get_conn() as conn:
        subscribed = _subscription(conn, "11")
        paused = _subscription(conn, "12", enabled=False)
        _subscription(conn, "13", deleted=True)
        _subscription(conn, "14", media_type="movie")
        direct = _watch(conn, "tmdb", "15", "999")
        mapped = _watch(conn, "douban", "db-one", "16")
        guessed = _watch(conn, "douban", "db-two", "17", confirmed=0,
                         poster="https://example.invalid/img?token=fixture-poster-secret")
        _watch(conn, "tmdb", "18", None, media_type="movie")

        bound = _rule(conn, "暂停规则", tmdb_id="21", default_season=0, enabled=False)
        mixed = _rule(conn, "混合源")
        unused = _rule(conn, "暂无匹配源")
        bound_release = _entry(conn, bound, "2026-12-20", identity=("21", 0, 5))
        old_show = _entry(conn, bound, "2026-12-20 12:41", identity=("22", 2, 7))
        without_identity = _entry(conn, bound, "2026-12-20 15:30")
        _entry(conn, mixed, "2026-12-20 08:00", identity=("23", 1, 1))
        _entry(conn, mixed, "2026-12-21 08:00", identity=("23", 1, 2))
        show_only = _entry(conn, mixed, "2026-12-21 08:10", identity=("24", None, None))
        _entry(conn, mixed, "2026-12-01 08:00", identity=("25", 1, 1))
        bad_source = _entry(conn, mixed, "2026-12-21 08:15", identity=("26", 1, 2),
                            key=build_media_key("27", "tv", 1, 2),
                            title="https://example.invalid/?token=fixture-title-secret")

    facts = subscription_calendar.calendar_sources(_START, _END)
    assert set(facts) == {"media", "watchlist", "rss", "entries", "downloads"}
    assert [row["id"] for row in facts["media"]] == [subscribed, paused]
    assert facts["media"][1] == {
        "id": paused, "tmdb_id": "12", "title": "追更剧集", "year": "2024", "poster_key": "/poster.jpg",
        "enabled": False, "monitor_mode": "selected", "seasons_json": "[0,2]", "include_specials": True,
    }
    assert facts["watchlist"] == [
        {"id": direct, "provider": "tmdb", "external_id": "15", "title": "收藏剧集",
         "year": "2024", "poster_key": "poster.jpg", "tmdb_id": "15"},
        {"id": mapped, "provider": "douban", "external_id": "db-one", "title": "收藏剧集",
         "year": "2024", "poster_key": "poster.jpg", "tmdb_id": "16"},
        {"id": guessed, "provider": "douban", "external_id": "db-two", "title": "收藏剧集",
         "year": "2024", "poster_key": "", "tmdb_id": ""},
    ]
    rss = {(row["id"], row["tmdb_id"]): row["default_season"] for row in facts["rss"]}
    assert rss == {
        (bound, ""): None, (bound, "21"): 0, (bound, "22"): None,
        (mixed, ""): None, (mixed, "23"): None, (mixed, "24"): None, (mixed, "25"): None,
        (unused, ""): None,
    }
    assert next(row for row in facts["rss"] if row["id"] == bound) == {
        "id": bound, "tmdb_id": "", "default_season": None, "name": "暂停规则", "enabled": False,
    }
    per_entry = {row["id"]: row for row in facts["entries"]}
    assert all((row["rss_item_id"], row["tmdb_id"]) in rss for row in per_entry.values())
    assert per_entry[bound_release] == {
        "id": bound_release, "rss_item_id": bound, "title": "发布标题", "tmdb_id": "21", "season": 0,
        "episode": 5, "status": "pending", "request_id": None, "published_at": "2026-12-20",
    }
    assert per_entry[old_show]["tmdb_id"] == "22"
    assert per_entry[without_identity]["tmdb_id"] == "" and per_entry[without_identity]["season"] is None
    assert per_entry[show_only]["tmdb_id"] == "24" and per_entry[show_only]["episode"] is None
    assert per_entry[bad_source]["title"] == "RSS 发布" and per_entry[bad_source]["tmdb_id"] == ""
    assert not facts["downloads"]
    assert "fixture-" not in repr(facts)


def test_rss_refresh_preserves_publication_instant_across_week_boundary(monkeypatch):
    from app.modules import rss
    from app.repositories import rss as rss_repo

    feeds = {
        "rss": """<rss version="2.0"><channel><title>RSS</title>
            <item><title>星海 02</title><guid>rfc</guid><pubDate>Sun, 20 Dec 2026 17:30:00 GMT</pubDate></item>
            <item><title>星海 03</title><guid>local</guid><pubDate>Mon, 21 Dec 2026 09:00:00</pubDate></item>
            </channel></rss>""",
        "atom": """<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom</title>
            <entry><title>星海 04</title><id>utc</id><published>2026-12-20T17:45:09Z</published></entry>
            <entry><title>星海 05</title><id>west</id><updated>2026-12-20T13:00:00-05:00</updated></entry>
            <entry><title>星海 06</title><id>east</id><updated>2027-01-01T00:10:00+09:00</updated></entry>
            </feed>""",
    }
    monkeypatch.setattr(rss, "_fetch_rss_payload", lambda url, **_: (
        feeds[url.rsplit("/", 1)[1]].encode(), {"content-type": "application/xml; charset=utf-8"},
    ))
    rule = rss_repo.add_rss_subscription("排期", "https://example.invalid/rss\nhttps://example.invalid/atom")
    engine = rss.RSSEngine()
    assert engine.refresh(rule)["new"] == 5
    with db.get_conn() as conn:
        conn.execute("UPDATE rss_entries SET pub_date='2026-12-20 17:30' WHERE title='星海 02'")
    assert engine.refresh(rule)["new"] == 0
    assert not subscription_calendar.calendar_sources("2026-12-14", _START)["entries"]
    entries = subscription_calendar.calendar_sources(_END, "2026-12-31")["entries"]
    assert [row["published_at"] for row in entries] == [
        "2026-12-21 01:30:00", "2026-12-21 01:45:09", "2026-12-21 02:00:00",
        "2026-12-21 09:00:00", "2026-12-31 23:10:00",
    ]


def test_publication_window_uses_beijing_midnights_and_prefilters_old_iso_dates(monkeypatch):
    with db.get_conn() as conn:
        rule = _rule(conn, "日期夹具")
        first = _entry(conn, rule, "2026-12-19T16:00:00Z")
        last = _entry(conn, rule, "2026-12-21T06:59:59-09:00")
        rfc = _entry(conn, rule, "Sat, 19 Dec 2026 16:40:00 +0000")
        day = _entry(conn, rule, "2026-12-21")
        local = _entry(conn, rule, "2026-12-20 09:15")
        _entry(conn, rule, "2026-12-19T15:59:59Z")
        _entry(conn, rule, "2026-12-21T16:00:00Z")
        _entry(conn, rule, "2026-12-20T25:00:00Z")
        _entry(conn, rule, "2026-02-30")
        _entry(conn, rule, "not a publication date")
        _entry(conn, rule, "")
        for _ in range(85):
            _entry(conn, rule, "2026-10-01 09:00")

    parsed = []
    original = subscription_calendar.rss_publication_time

    def observe(value):
        parsed.append(value)
        return original(value)

    monkeypatch.setattr(subscription_calendar, "rss_publication_time", observe)
    facts = subscription_calendar.calendar_sources(_START, _END)
    assert [(row["id"], row["published_at"]) for row in facts["entries"]] == [
        (first, "2026-12-20 00:00:00"), (rfc, "2026-12-20 00:40:00"),
        (local, "2026-12-20 09:15:00"), (day, "2026-12-21"), (last, "2026-12-21 23:59:59"),
    ]
    assert len(parsed) == 9
    assert "2026-10-01 09:00" not in parsed


def _request(conn, label, *, status, target="guangya", qb="", gy="", organize="", started=0,
             local_import="", strm="", cleared=False):
    return conn.execute(
        "INSERT INTO download_requests(request_key,kind,title,status,targets,qb_status,gy_status,organize_status,"
        "organize_started,local_import_status,strm_status,attention_cleared_at,created_at,updated_at) "
        "VALUES(?,'magnet','离线下载',?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (label, status, target, qb, gy, organize, started, local_import, strm, _STAMP if cleared else None, _STAMP, _STAMP),
    ).fetchone()[0]


def _admission(conn, subscription_id, episode, request_id, status, *, tmdb_id="51", target="guangya", key=None):
    conn.execute(
        "INSERT INTO media_download_admissions(media_key,tmdb_id,media_type,season,episode,subscription_id,"
        "request_id,target_scope,status,created_at,updated_at) VALUES(?,?,'tv',1,?,?,?,?,?,?,?)",
        (key or build_media_key(tmdb_id, "tv", 1, episode), tmdb_id, episode, subscription_id,
         request_id, target, status, _STAMP, _STAMP),
    )


def test_download_facts_use_real_request_and_most_recent_exact_episode():
    with db.get_conn() as conn:
        subscription_id = _subscription(conn, "51", enabled=False)
        rule = _rule(conn, "RSS 实际交付", tmdb_id="51")
        another_rule = _rule(conn, "RSS 重叠规则")
        running = _request(conn, "running", status="submitted", gy="submitted")
        _admission(conn, subscription_id, 1, running, "submitted")
        organize = _request(conn, "organize", status="completed", gy="completed", organize="queued")
        _admission(conn, subscription_id, 2, organize, "processing")
        unknown = _request(conn, "unknown", status="manual_review", gy="outcome_unknown")
        _admission(conn, subscription_id, 3, unknown, "processing")
        failed = _request(conn, "failed", status="failed", gy="failed")
        _admission(conn, subscription_id, 4, failed, "failed")
        skipped = _request(conn, "skip", status="completed", gy="completed", organize="skipped", started=1, cleared=True)
        _admission(conn, subscription_id, 5, skipped, "failed")
        confirmed_review = _request(conn, "confirmed-old", status="manual_review", gy="outcome_unknown", cleared=True)
        _admission(conn, subscription_id, 6, confirmed_review, "completed")
        qb_completed = _request(conn, "ended-qb", status="completed", target="qb", qb="completed")
        _admission(conn, subscription_id, 7, qb_completed, "processing", target="qb")
        importing = _request(conn, "import", status="completed", target="qb", qb="completed", local_import="queued")
        _admission(conn, subscription_id, 8, importing, "processing", target="qb")
        _admission(conn, subscription_id, 9, running, "submitted", key=build_media_key("51", "tv", 1, 10))
        _admission(conn, subscription_id, 10, failed, "failed")
        _admission(conn, subscription_id, 10, None, "released")

        _entry(conn, rule, "2026-12-01", identity=("51", 1, 20), status="downloaded", target="guangya", request_id=running)
        _entry(conn, another_rule, "2026-12-20", identity=("51", 1, 20), status="downloaded", target="guangya", request_id=running)
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 21), status="skipped", target="guangya", request_id=running)
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 22), status="downloaded", target="guangya")
        peer_unknown = _request(conn, "peer-unknown", status="manual_review", target="both", qb="completed", gy="outcome_unknown")
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 23), status="downloaded", target="qb", request_id=peer_unknown)
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 24), status="downloaded", target="guangya", request_id=peer_unknown)

        older_request = _request(conn, "old-target-failure", status="failed", gy="failed")
        _admission(conn, subscription_id, 25, older_request, "failed")
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 26), status="failed", target="guangya", request_id=older_request)
        newer_request = _request(conn, "new-target-active", status="downloading", gy="downloading")
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 25), status="downloaded", target="guangya", request_id=newer_request)
        newest_request = _request(conn, "new-target-finished", status="completed", target="qb", qb="completed")
        _admission(conn, subscription_id, 26, newest_request, "completed", target="qb")
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 27), status="failed", target="guangya", request_id=older_request)
        _entry(conn, rule, "2026-12-20", identity=("51", 1, 27), status="skipped", target="guangya", request_id=newer_request)
        skipped_with_strm = _request(conn, "skip-with-strm", status="completed", gy="completed",
                                     organize="skipped", started=1, strm="running")
        _admission(conn, subscription_id, 28, skipped_with_strm, "processing")

    downloads = subscription_calendar.calendar_sources(_START, _END)["downloads"]
    assert downloads == [
        {"tmdb_id": "51", "season": 1, "episode": episode, "request_id": request, "phase": phase}
        for episode, request, phase in (
            (1, running, "downloading"), (2, organize, "processing"), (3, unknown, "review"),
            (4, failed, "failed"), (8, importing, "processing"), (20, running, "downloading"),
            (24, peer_unknown, "review"), (25, newer_request, "downloading"), (28, skipped_with_strm, "processing"),
        )
    ]


@pytest.mark.parametrize("start,end", [("2026-12-21", "2026-12-20"), ("20261220", _END), ("2026-02-30", _END)])
def test_invalid_range_rejected_without_opening_database(monkeypatch, start, end):
    def forbidden():
        pytest.fail("非法日期不应查询数据库")

    monkeypatch.setattr(db, "get_conn", forbidden)
    with pytest.raises(ValueError):
        subscription_calendar.calendar_sources(start, end)


def test_empty_snapshot_uses_one_read_only_transaction(monkeypatch):
    connect = db.get_conn
    connections = []
    statements = []

    @contextmanager
    def trace():
        with connect() as conn:
            connections.append(conn)
            conn.set_trace_callback(statements.append)
            yield conn
            assert conn.total_changes == 0
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1

    monkeypatch.setattr(db, "get_conn", trace)
    assert subscription_calendar.calendar_sources(_START, _END) == {
        "media": [], "watchlist": [], "rss": [], "entries": [], "downloads": [],
    }
    assert len(connections) == 1
    assert statements[:2] == ["PRAGMA query_only=ON", "BEGIN"]
    assert sum(sql.startswith(("SELECT", "WITH")) for sql in statements) == 7
