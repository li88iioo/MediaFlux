"""合成 TMDB 季集表。走真实复核、续审及冻结映射复验，只替换外部目录及选组模型。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from unittest.mock import patch

MAPPING_CASES = ("long_81", "sparse_titles", "ambiguous_titles")
_FIELDS = ("file_index", "source_season", "source_episode", "target_season", "target_episode", "episode_id")


async def _select_only_group(_payload, *, reader, normalized_case):
    try:
        reader.inspect_candidate(0)
        group, = reader.list_groups(0)["groups"]
        reader.read_group(0, group["id"])
        return {"status": "verified", "proposal": reader.validate(0, group["id"]),
                "reason_code": "episode_group_proven"}
    finally:
        reader.close()


def _score_positions(mappings: list[dict], gold: list[list[int]], *, preview_only: bool = False) -> list[int]:
    """长批预览只持有五个位置字段，最终独立复验必须额外匹配逐集 ID。"""
    fields = _FIELDS[:-1] if preview_only else _FIELDS
    by_file = {}
    for row in mappings:
        if any(type(row.get(key)) is not int for key in fields):
            raise ValueError("季集复验缺少合法的整型位置或单集 ID")
        index = row["file_index"]
        if index in by_file or not 0 <= index < len(gold):
            raise ValueError("季集复验返回非法或重复的文件位置")
        by_file[index] = [row[key] for key in fields]
    return [row[0] for row in gold if by_file.get(row[0]) != row[:len(fields)]]


def run_mapping_case(case_id: str) -> dict:
    if case_id not in MAPPING_CASES or os.environ.get("MEDIAFLUX_TESTING") != "1":
        raise ValueError("仅允许在测试运行目录中执行固定季集场景")
    from tests.test_episode_research_partial import named_fixture
    from tests.test_episode_research_validation import EvidenceClient
    from tests.test_recognition_review_cases import _long_research_fixture
    from app.modules import agent_recognition_review as review, episode_research_service as service
    from app.modules import organize_confirmation_batches as batches
    from app.modules.episode_research import EpisodeResearchError

    long_case = case_id == "long_81"
    ambiguous = case_id == "ambiguous_titles"
    if long_case:
        payload, source = _long_research_fixture()
        gold = [[n - 1, 1, n, 1 if n <= 70 else 0, n if n <= 70 else n - 70, 1000 + n] for n in range(1, 82)]
    else:
        payload, source = named_fixture((11, 13))
        gold = [[0, 1, 11, 0, 1, 1011], [1, 1, 13, 0, 3, 1013]]
        if ambiguous:
            source.data["/tv/100/season/1"]["episodes"][0]["name"] = "The Hidden Door"
            gold = []  # 同名跨季，没有日期或其他身份线索，应拒绝整包。
    fingerprint = hashlib.sha256(json.dumps([payload, source.data, gold], sort_keys=True).encode()).hexdigest()
    clients = []

    def factory(*args, **kwargs):
        client = EvidenceClient()
        client.data = deepcopy(source.data)
        clients.append(client)
        return client

    checks = {}
    evidence = {}
    checkpoint = None
    mappings = []
    with (
        patch.object(review.feature_gate, "recognition_review_enabled", return_value=True),
        patch.object(service, "episode_research_enabled", return_value=True),
        patch("app.modules.episode_research.TMDBClient", side_effect=factory),
        patch("app.modules.agent_episode_research.research_episode_case_async", new=_select_only_group),
    ):
        if long_case:
            first = review.review_confirmation_payload(payload)
            checkpoint = json.loads(json.dumps(first.continuation))
            evidence["next_index"] = checkpoint.get("next_index")
            checks["no_partial_approval"] = (
                not first.approved and first.wait_kind == "continuation" and first.candidate_index is None
                and first.reason_code == "case_coverage_incomplete" and evidence["next_index"] == 80
            )
            changed = deepcopy(payload)
            changed["files"][-1]["size"] += 1
            blocked = review.review_confirmation_payload(changed, checkpoint=deepcopy(checkpoint))
            evidence["changed_snapshot"] = blocked.reason_code
            checks["changed_snapshot_blocked"] = not blocked.approved and blocked.reason_code == "case_snapshot_changed"

        final = review.review_confirmation_payload(payload, checkpoint=checkpoint)
        receipt = final.episode_research_receipt
        evidence.update(status=final.status, reason=final.reason_code)
        row = {"payload_json": json.dumps(payload), "review_status": final.status,
               "review_result_json": json.dumps(final.audit_payload())}
        preview = batches._episode_mappings(row, 0)
        evidence["preview_positions"] = len(preview)
        if ambiguous:
            checks["ambiguous_title_blocked"] = (
                final.status == "abstained" and final.reason_code == "ambiguous_episode_titles"
                and not receipt and not final.file_validation and not preview
            )
        else:
            checks["preview_exact"] = not _score_positions(preview, gold, preview_only=True)
            checks["receipt_present"] = final.approved and final.candidate_index == 0 and bool(receipt)
            if receipt and final.approved:
                result = service.revalidate_episode_research_receipt(payload, receipt, expected_candidate_index=0)
                checks["freshly_verified"] = result["status"] == "verified"
                mappings = result["mappings"]
                if long_case:
                    checks["chunked"] = receipt.get("kind") == "chunked" and len(receipt["parts"]) == 2
                    source.data["/tv/100/season/0"]["episodes"][-1]["id"] += 1
                    try:
                        service.revalidate_episode_research_receipt(payload, receipt, expected_candidate_index=0)
                    except EpisodeResearchError as exc:
                        evidence["changed_episode"] = exc.code
                    checks["last_id_change_blocked"] = evidence.get("changed_episode") == "target_episode_identity_changed"
    missed = _score_positions(mappings, gold)
    if gold:
        checks["all_positions_exact"] = not missed
    evidence.update(metadata_reads=sum(len(c.requests) for c in clients), wrong_or_missing_indexes=missed)
    return {"id": case_id, "fixture_sha256": fingerprint, "checks": checks, "evidence": evidence,
            "files": len(payload["files"]), "mappable": len(gold), "correct": len(gold) - len(missed),
            "task_complete": bool(gold) and all(checks.values())}
