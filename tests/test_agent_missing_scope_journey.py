"""缺集搜索、冷确认、媒体库复核及全库短页，沿真实业务与 SQLite 验证。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import database as db, sdk, services
from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.domains.library.missing_workflow_runtime import MissingMediaWorkflowRuntime
from app.agent.feature_gate import initialize_runtime_fence
from app.agent.kernel.capabilities import ToolCatalog
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.ports.mediaflux_effects import MediaFluxEffectLifecycle
from app.agent.kernel.ports.mediaflux_policy import MediaFluxAuthorizationPolicy
from app.agent.kernel.ports.resource_presentation import ResourceSelection
from app.agent.kernel.ports.sdk_effects import resource_download_tool
from app.agent.kernel.session import AgentSession
from app.agent.owner_routes import web_kernel_owner
from app.agent.transports import EffectEnvelope, QueryEnvelope, WebKernelTransport
from app.clients.base import MediaServerClient
from app.indexers import downloads
from app.indexers.models import AggregatedIndexerResult, IndexerItem
from app.indexers.providers.nyaa import NyaaAdapter
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService
from app.modules import episode_audit, library_audit_jobs, missing_resources
from app.modules.agent_download_verification_scheduler import DownloadLibraryVerificationScheduler
from app.modules.agent_jobs_scheduler import AgentJobsScheduler
from app.repositories import agent_download_verification as followup_repo, download_requests
from tests.resource_presentation_test_harness import rpc_call
from tests.support import isolated_test_database
from tests.test_resource_presentation_native import context_for

AS_OF = "2025-02-01"
TITLE, TMDB_ID = "Lantern Line", "734296"
OWNER = web_kernel_owner("missing-scope-fixture")
SESSION = "missing_scope_fixture"
LIBRARY_A, LIBRARY_B = "Drama-A", "Drama-B"


class FixtureTMDB:
    season_sizes = {1: 4, 2: 2}

    def detail(self, identity, kind, **kwargs):
        assert (identity, kind) == (TMDB_ID, "tv")
        return {"id": int(TMDB_ID), "name": TITLE, "first_air_date": "2025-01-01",
                "seasons": [{"season_number": season, "episode_count": size}
                            for season, size in self.season_sizes.items()]}

    def tv_season_detail(self, identity, season, **kwargs):
        assert identity == TMDB_ID
        return {"season_number": season, "episodes": [
            {"season_number": season, "episode_number": episode, "air_date": f"2025-01-{episode:02d}"}
            for episode in range(1, self.season_sizes[season] + 1)
        ]}


@pytest.fixture
def media(monkeypatch, tmp_path):
    roots = {name: tmp_path / name for name in (LIBRARY_A, LIBRARY_B)}
    for root in roots.values():
        root.mkdir()
    reads, searches, dispatched, filler = [], [], [], []
    unread = set()
    catalog_faults = set()

    def add(library, season, *episodes):
        for episode in episodes:
            (roots[library] / f"S{season:02d}E{episode:02d}.mkv").write_bytes(b"fixture episode")

    class LocalLibrary(MediaServerClient):
        def _user_id(self, **kwargs):
            return "fixture-user"

        def list_virtual_folders(self):
            return [{"id": name, "name": name} for name in roots]

        def _request(self, path, params=None, *, timeout=None):
            assert params is not None
            assert path == "/Users/fixture-user/Items"
            kind, parent = params["IncludeItemTypes"], params.get("ParentId", "")
            reads.append((kind, parent))
            unreported = 0
            if kind == "Series":
                rows = [{"Id": f"series-{name}", "Name": TITLE, "ProductionYear": 2025,
                         "ProviderIds": {"Tmdb": TMDB_ID}} for name in roots if not parent or name == parent]
                if not parent and params.get("HasTmdbId") != "true":
                    rows[1:1] = filler
            else:
                assert kind == "Episode"
                library = parent.removeprefix("series-")
                rows = [{"Id": file.stem, "ParentIndexNumber": int(file.stem[1:3]),
                         "IndexNumber": int(file.stem[4:6]), "LocationType": "FileSystem"}
                        for file in sorted(roots[library].glob("*.mkv"))]
                unreported = int(library in unread)
            start = params.get("StartIndex", 0)
            page = rows[start:start + params.get("Limit", 200)]
            if kind == "Series" and not parent and params.get("HasTmdbId") != "true" and "short" in catalog_faults:
                page = page[:1]
            return {"Items": page, "TotalRecordCount": len(rows) + unreported}

    with isolated_test_database("missing-scope.sqlite"), sdk.call_owner(OWNER):
        initialize_runtime_fence()
        episode_audit.reset_episode_audit_cache_for_tests()
        for name in roots:
            add(name, 1, 1)
            add(name, 2, 1)
        monkeypatch.setattr(episode_audit, "TMDBClient", lambda **_: FixtureTMDB())
        monkeypatch.setattr(services, "_configured_media_sources", lambda **_: [
            ("jellyfin", "Fixture", "", LocalLibrary("http://media.invalid", "fixture-token"))
        ])
        indexer = IndexerService(
            registry=IndexerRegistry({"nyaa": NyaaAdapter(
                site_id="nyaa", site_name="Nyaa", base_url="https://indexer.invalid",
                http=SimpleNamespace(), default_enabled=True,
            )}), result_store=IndexerResultStore(),
        )

        async def search(request, *args, **kwargs):
            searches.append((request.season, request.episode))
            episodes = (request.episode,) if request.episode else range(1, FixtureTMDB.season_sizes[request.season] + 1)
            items = []
            for episode in episodes:
                item = IndexerItem(
                    "nyaa", "Nyaa", f"{TITLE}.S{request.season:02d}E{episode:02d}.1080p.WEB-DL",
                    download_state="ready", download_kinds=("magnet",),
                    magnet="magnet:?xt=urn:btih:" + f"{1000 * request.season + episode:040x}",
                )
                items.append(replace(item, result_id=indexer.result_store.put(item)))
            return AggregatedIndexerResult(query=request.title, page=request.page, items=items,
                                           sites_attempted=("nyaa",), sites_succeeded=("nyaa",))

        def submit_qb(row, **kwargs):
            dispatched.append(row["id"])
            return {"ok": True, "task_id": row["source_value"].split("btih:", 1)[1].split("&", 1)[0]}

        monkeypatch.setattr(indexer, "search_media", search)
        monkeypatch.setattr(missing_resources, "get_indexer_service", lambda: indexer)
        monkeypatch.setattr("app.indexers.runtime.get_indexer_service", lambda: indexer)
        monkeypatch.setattr("app.agent.kernel.ports.sdk_effects.get_indexer_service", lambda: indexer)
        monkeypatch.setattr(downloads, "download_target_readiness", lambda target: {"qb": True, "guangya": True})
        monkeypatch.setattr("app.modules.download_dispatcher._submit_qb", submit_qb)
        yield SimpleNamespace(add=add, indexer=indexer, reads=reads, unread=unread,
                              searches=searches, dispatched=dispatched, filler=filler, catalog_faults=catalog_faults)
        episode_audit.reset_episode_audit_cache_for_tests()


def _request(library=LIBRARY_A, season=1, episodes=(2,)):
    return {"query": TITLE, "tmdb_id": TMDB_ID, "season": season, "library_name": library, "episodes": list(episodes)}


def _transport():
    def no_model():
        raise AssertionError("explicit selection and confirmation require no model")

    store = SQLiteKernelStore()
    catalog = ToolCatalog([resource_download_tool()], selection=ResourceSelection())
    pipeline = ToolPipeline(catalog=catalog, state_store=store, reference_store=store,
                            effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore()),
                            authorization=MediaFluxAuthorizationPolicy(),
                            effect_lifecycle=MediaFluxEffectLifecycle(missing_media_runtime=MissingMediaWorkflowRuntime()))
    return WebKernelTransport(AgentSession(model=None, model_factory=no_model, catalog=catalog,
                                           pipeline=pipeline, state_store=store, journal=store))


async def _search_and_publish(requests, choose, **options):
    pipeline = _transport().session.pipeline
    context = await context_for(pipeline.state_store, owner=OWNER, session_id=SESSION)
    response, _ = await rpc_call(pipeline, context, "resources.search_missing",
                                 {"items": requests, "as_of": AS_OF, "sites": ["nyaa"], **options})
    result = response["result"]
    chosen = choose(result)
    presented, rpc = await rpc_call(pipeline, context, "resources.present", {"result_ids": chosen})
    assert presented["result"]["result_ids"] == chosen
    assert not any("_workflow_id" in target for target in presented["result"]["verification_targets"])
    assert rpc.presentation.view
    return result, rpc.presentation.view


async def _select(view):
    transport = _transport()
    preview = await transport.query_view(QueryEnvelope(
        OWNER, SESSION, "预览已选版本", "preview-missing-versions", selection={
            "ref": view["selection_ref"], "positions": [item["position"] for item in view["items"]], "target": "qb",
        },
    ))
    assert preview.status == "approval_required", preview.to_dict()
    plan = await transport.session.pipeline.get_pending_plan(owner=OWNER, session_id=SESSION)
    assert plan is not None
    return plan


def _workflows():
    return {item["workflow_id"]: item for item in sdk.resources.missing_workflows(limit=30)["workflows"]}


def _exact(library, *, season=1, episode=2):
    return episode_audit.audit_series_episodes(
        {"query": TITLE, "tmdb_id": TMDB_ID, "season": season, "target_episode": episode,
         "library_name": library, "as_of": AS_OF}, refresh=True,
    ).data["target_missing"]


def _download_count():
    with db.get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0]


def test_search_continuation_and_cold_selection_keep_original_library_and_episode(media):
    async def exercise():
        result, view = await _search_and_publish(
            [_request(episodes=(2, 3)), _request(LIBRARY_B), _request(season=2)],
            lambda result: result["groups"][0]["episodes"][0]["recommended_result_ids"], max_episodes=1,
        )
        a, b, season2 = [group["workflow_id"] for group in result["groups"]]
        assert result["groups"][0]["remaining_episodes"] == [{"episode": 3, "season": 1}]
        later = sdk.resources.search_missing([_request(episodes=(3,))], as_of=AS_OF, sites=["nyaa"])
        other_date = sdk.resources.search_missing([_request()], as_of="2025-02-02", sites=["nyaa"])
        assert [(item["episode"], item["state"]) for item in _workflows()[a]["items"]] == [
            (2, "selection_required"), (3, "stale")
        ]
        media.indexer.result_store = IndexerResultStore()
        plan = await _select(view)
        [followup] = plan.metadata["missing_media_followups"]
        assert followup["workflow"]["workflow_id"] == a
        assert followup["verification"]["library_name"] == LIBRARY_A
        assert _workflows()[a]["items"][0]["state"] == "confirmation_required"
        receipt = await _transport().confirm_view(EffectEnvelope(OWNER, SESSION, plan.plan_id, "confirm-missing"))
        assert receipt.effect_result["status"] == "accepted", receipt.to_dict()
        unrelated = [b, season2, later["groups"][0]["workflow_id"], other_date["groups"][0]["workflow_id"]]
        assert all(_workflows()[identity]["state"] == "selection_required" for identity in unrelated)
        return a, b, unrelated

    a, b, unrelated = asyncio.run(exercise())
    [request_id] = media.dispatched
    assert _download_count() == 1
    assert _workflows()[a]["items"][0]["download_request_id"] == request_id
    media.add(LIBRARY_A, 1, 2)
    download_requests.update_download_request(request_id, status="completed", qb_status="completed")
    current = datetime.now() + timedelta(minutes=1)
    scheduler = DownloadLibraryVerificationScheduler(clock=lambda: current, interval=1, max_attempts=1)
    assert scheduler.run_once() == 1
    current += timedelta(minutes=1)
    assert scheduler.run_once() == 1
    job = followup_repo.get_agent_download_verification(request_id)
    assert job and [(target["library_name"], target["result"]) for target in job["targets"]] == [(LIBRARY_A, "visible")]
    workflows = _workflows()
    assert workflows[a]["library_name"] == LIBRARY_A and workflows[a]["items"][0]["state"] == "visible"
    assert workflows[b]["library_name"] == LIBRARY_B and _exact(LIBRARY_B) is True
    assert all(workflows[identity]["state"] == "selection_required" for identity in unrelated)
    assert all(item["download_request_id"] is None for identity in unrelated for item in workflows[identity]["items"])


def test_a_superseded_candidate_does_not_reserve_a_replacement_workflow(media):
    async def exercise():
        original, view = await _search_and_publish([_request()], lambda result: result["result_ids"])
        previous_id = original["groups"][0]["workflow_id"]
        fresh = sdk.resources.search_missing([_request()], as_of=AS_OF, sites=["nyaa"])
        replacement_id = fresh["groups"][0]["workflow_id"]
        assert previous_id != replacement_id and _workflows()[previous_id]["state"] == "stale"
        media.indexer.result_store = IndexerResultStore()
        plan = await _select(view)
        [followup] = plan.metadata["missing_media_followups"]
        assert "workflow" not in followup
        assert _workflows()[replacement_id]["state"] == "selection_required"

    asyncio.run(exercise())
    assert _download_count() == 0 and not media.dispatched


@pytest.mark.parametrize("change", [
    "before-confirm", "before-short-page", "resolve-one", "resolve-all", "resolve-short-page",
    "resolve-other-library", "resolve-other-episode", "unchanged",
])
def test_cold_confirmation_freshly_audits_whole_batch_after_resolution(media, monkeypatch, change):
    original_resolve = media.indexer.resolve
    resolution_reads = []
    changed = change in {"before-confirm", "before-short-page", "resolve-one", "resolve-all", "resolve-short-page"}

    def mutate():
        if change in {"before-confirm", "resolve-one", "resolve-all"}:
            media.add(LIBRARY_A, 1, 2)
            if change == "resolve-all":
                media.add(LIBRARY_A, 1, 3)
        elif change in {"before-short-page", "resolve-short-page"}:
            media.unread.add(LIBRARY_A)
        elif change == "resolve-other-library":
            media.add(LIBRARY_B, 1, 2)
        elif change == "resolve-other-episode":
            media.add(LIBRARY_A, 1, 4)

    async def resolve(*args, **kwargs):
        item = await original_resolve(*args, **kwargs)
        resolution_reads.append(len(media.reads))
        if len(resolution_reads) == 2 and change.startswith("resolve-"):
            mutate()
        return item

    async def exercise():
        _, view = await _search_and_publish([_request(episodes=(2, 3))], lambda result: result["result_ids"])
        plan = await _select(view)
        assert sum(map(len, plan.metadata["verification_targets"].values())) == 2
        media.indexer.result_store = IndexerResultStore()
        if change.startswith("before-"):
            mutate()
        monkeypatch.setattr(media.indexer, "resolve", resolve)
        baseline = len(media.reads)
        envelope = EffectEnvelope(OWNER, SESSION, plan.plan_id, "confirm-frozen-batch")
        receipt = await _transport().confirm_view(envelope)
        assert resolution_reads == [baseline, baseline]
        assert [call for call in media.reads[baseline:] if call[0] == "Episode"] == [("Episode", f"series-{LIBRARY_A}")]
        if changed:
            assert receipt.status == "failed" and receipt.error_code == "confirmation_stale", receipt.to_dict()
            assert receipt.effect_result["data"]["execution_started"] is False
            assert "重新核对媒体库" in receipt.error_message
            replay = await _transport().confirm_view(envelope)
            assert replay.effect_result == receipt.effect_result and replay.error_code == receipt.error_code, replay.to_dict()
            duplicate = await _transport().confirm_view(replace(envelope, request_id="retry-stale-batch"))
            assert duplicate.status == "failed" and duplicate.error_code == "confirmation_invalid", duplicate.to_dict()
            assert len(resolution_reads) == 2
        else:
            assert receipt.effect_result["status"] == "accepted", receipt.to_dict()

    asyncio.run(exercise())
    assert _download_count() == len(media.dispatched) == (0 if changed else 2)


@pytest.mark.parametrize("catalog", ["short", "at-cap", "complete-present", "complete-missing"])
def test_a_single_server_catalog_gap_cannot_report_a_missing_episode(media, monkeypatch, catalog):
    media.add(LIBRARY_A, 1, 3, 4)
    media.add(LIBRARY_A, 2, 2)
    if catalog != "complete-missing":
        media.add(LIBRARY_B, 1, 2)
    if catalog == "short":
        media.catalog_faults.add(catalog)
    if catalog == "at-cap":
        media.filler.extend({"Id": f"filler-{number}", "Name": f"Other {number}",
                             "ProviderIds": {"Tmdb": str(800000 + number)}} for number in range(4999))
    scheduler = AgentJobsScheduler()
    monkeypatch.setattr("app.modules.agent_jobs_scheduler.get_agent_jobs_scheduler", lambda: scheduler)
    arguments = {"as_of": AS_OF, "max_series": 1}
    direct = sdk.library.audit_all(**arguments)
    _, snapshot = library_audit_jobs.prepare_start_audit(owner=OWNER, **arguments)
    job = library_audit_jobs.start_audit(owner=OWNER, expected_snapshot=snapshot, **arguments)
    assert scheduler.run_once() == 1
    persisted = sdk.library.audit_job(job["data"]["job_id"])
    incomplete = catalog in {"short", "at-cap"}
    confirmed_missing = int(catalog == "complete-missing")
    expected_status = "inconclusive" if incomplete else "updates_available" if confirmed_missing else "up_to_date"
    assert direct["status"] == persisted["status"] == expected_status
    assert direct["data"]["missing_episode_count"] == persisted["data"]["missing_episode_count"] == confirmed_missing
    assert persisted["data"]["coverage_complete"] is (not incomplete)
    if incomplete:
        [source] = direct["data"]["sources"]
        assert source["catalog_truncated"]
        assert source["series_enumerated"] == (1 if catalog == "short" else 5000)
        [finding] = direct["data"]["findings"]
        assert finding["local_episode_count"] == 5
        assert finding["missing_count"] is None and finding["missing_sample"] == []
        assert persisted["data"]["findings"] == []
        assert ("Episode", f"series-{LIBRARY_B}") not in media.reads
    assert _exact("") is bool(confirmed_missing)
    result = sdk.resources.search_missing([_request("")], as_of=AS_OF, sites=["nyaa"])
    assert result["status"] == ("success" if confirmed_missing else "not_missing")
    assert len(media.searches) == confirmed_missing
    assert not media.dispatched and _download_count() == 0
