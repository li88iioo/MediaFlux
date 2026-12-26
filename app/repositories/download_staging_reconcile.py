"""确认收尾持久意图：与确认终态同事务写入，不承担任何 provider I/O。"""
from __future__ import annotations

import json
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta

from app import database as db
from app.repositories.download_requests import _GUANGYA_FOLLOWUP_ALLOWED_SQL
from app.repositories import organize_history as organize_history_repo
from app.repositories.download_staging import (
    _unsafe_confirmation_stats,
    confirmation_matches_request,
    list_staging_cleanup_requests,
    requests_for_download_confirmation,
    same_staging_identity,
    staging_confirmation_summary,
    staging_identity_snapshot,
)

LEGACY_CURSOR_KEY = 'download_staging_reconcile.legacy_cursor_id'
_MAX_BATCH = 40


def _object(encoded) -> dict:
    try:
        value = json.loads(encoded or '{}')
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _success(encoded) -> bool:
    stats = _object(encoded)
    moved = stats.get('moved')
    recycled = stats.get('duplicate_recycled')
    return (
        ((type(moved) is int and moved > 0) or (type(recycled) is int and recycled > 0))
        and not _unsafe_confirmation_stats(encoded)
    )


def _eligible(row: dict) -> bool:
    return (
        bool(row.get('guangya_followup_allowed'))
        and int(row.get('gy_isolated') or 0) == 1
        and int(row.get('organize_started') or 0) >= 0
        and row.get('organize_status') in ('completed', 'requires_manual')
        and row.get('gy_staging_cleanup_status') in ('', None, 'pending', 'retained', 'completed', 'skipped')
        and str(row.get('gy_target_dir') or '').strip() not in ('', '0')
        and bool(str(row.get('gy_staging_parent_dir') or '').strip())
        and bool(str(row.get('gy_staging_name') or '').strip())
    )


def _card_outcome(card, count: int) -> str:
    status = card['status']
    if status in ('pending', 'queued', 'running'):
        return 'pending'
    if not card['completed_at']:
        return ''
    if status == 'failed':
        return 'failed'
    result = _object(card['result_json'])
    resolution = result.get('resolution')
    if status == 'cancelled' and resolution in ('skipped', 'deferred'):
        return resolution
    if status == 'expired' and resolution == 'expired':
        return 'expired'
    if status == 'completed' and not _unsafe_confirmation_stats(card['result_json']):
        if result.get('moved') == 0 and result.get('skipped') == count and not result.get('duplicate_recycled'):
            return 'skipped'
        return 'completed'
    return ''


def _corrected_confirmation_members(conn, card, payload: dict) -> Counter[str]:
    """原卡成员只从仍生效的主视频日志及绑定该卡的成功重整步骤取证。"""
    step_bound = payload.get('_organize_step_upper_bound', 0)
    rows = conn.execute(
        """
        WITH members AS (
            SELECT json_extract(value,'$.file_id') AS file_id,
                   json_extract(value,'$.parent_id') AS parent_id,
                   json_extract(value,'$.name') AS name,
                   json_extract(value,'$.size') AS size,
                   json_extract(value,'$.etag') AS etag
            FROM json_each(:files) WHERE type='object'
        )
        SELECT CASE WHEN l.source_dir_id=:source AND l.status='success'
               AND l.operation_type='reorganize' AND l.legacy_incomplete=0
               AND i.role='video' AND i.status='success'
               AND i.original_parent_id=m.parent_id AND i.original_name=m.name
               AND (m.size IS NULL OR i.size=m.size)
               AND (COALESCE(m.etag,'')='' OR i.etag=m.etag COLLATE NOCASE)
               AND i.target_parent_id<>'' AND i.target_parent_id<>i.original_parent_id
               AND i.current_parent_id=i.target_parent_id AND i.current_name=i.target_name
               AND l.current_parent_id=i.current_parent_id AND l.current_name=i.current_name
               AND EXISTS (
                   SELECT 1 FROM organize_operation_steps s JOIN organize_operation_steps first
                     ON first.log_id=s.log_id AND first.operation_token=s.operation_token AND first.step_index=1
                   WHERE s.log_id=l.id AND s.operation_token=l.operation_token AND s.file_id=m.file_id
                     AND s.action='move_rename' AND s.status='success' AND s.id>:step_bound
                     AND s.to_parent_id=i.target_parent_id AND s.to_name=i.target_name
                     AND s.finished_at>=:created AND (:completed='' OR s.finished_at<=:completed)
                     AND CASE WHEN json_valid(first.state_before_json)
                        THEN json_extract(first.state_before_json,'$.correction_confirmation_id') END=:token
               ) THEN 'archived'
               WHEN (l.status='deleted' OR l.status IN ('reorganizing','partial_failed','rollback_failed')
                     OR COALESCE(NULLIF(i.current_parent_id,''),NULLIF(l.current_parent_id,''),m.parent_id)<>m.parent_id
                     OR COALESCE(NULLIF(i.current_name,''),NULLIF(l.current_name,''),m.name)<>m.name)
               THEN 'unverified' ELSE 'remaining' END AS outcome
        FROM members m LEFT JOIN organize_log l ON l.id=(
            SELECT id FROM organize_log WHERE source='guangya' AND file_id=m.file_id ORDER BY id DESC LIMIT 1
        ) LEFT JOIN organize_log_items i ON i.log_id=l.id AND i.file_id=m.file_id
        """,
        {"files": json.dumps(payload['files']), "source": str(payload['source_dir_id']), "token": card['token'],
         "step_bound": step_bound if type(step_bound) is int and step_bound >= 0 else None, "created": card['created_at'],
         "completed": card['completed_at'] or ''},
    )
    return Counter(row['outcome'] for row in rows)


def _confirmation_progress(conn, row, source: dict) -> tuple[str, str, str | None] | None:
    """按当前票据的主视频计数。缺组、重叠、换绑均不能凭部分回执结束整单。"""
    from app.repositories.organize_confirmations import confirmation_member_ids

    expected = source.get('need_confirm')
    if type(expected) is not int or expected <= 0:
        return None
    cards = conn.execute(
        "SELECT c.token,c.status,c.payload_json,c.result_json,c.created_at,c.completed_at FROM organize_confirmations c "
        "WHERE c.organize_task_id=? AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)", (row['organize_task_id'],),
    )
    seen: set[str] = set()
    counts: Counter[str] = Counter()
    finished = ''
    for card in cards:
        payload = _object(card['payload_json'])
        if str(payload.get('source_dir_id')) != row['gy_target_dir']:
            continue
        if (payload.get('organize_task_id') != row['organize_task_id']
                or payload.get('kind', 'guangya') != 'guangya'
                or not confirmation_matches_request(payload, row['id'])
                or not isinstance(payload.get('files'), list)):
            return None
        members = confirmation_member_ids(payload, companions=False)
        count = len(members)
        if not count or count != len(payload['files']) or not seen.isdisjoint(members):
            return None
        seen.update(members)
        outcome = _card_outcome(card, count)
        if not outcome:
            return None
        if outcome in ('pending', 'skipped', 'deferred', 'expired', 'failed'):
            corrected = _corrected_confirmation_members(conn, card, payload)
            counts['archived'] += corrected['archived']
            unverified = corrected['unverified'] if outcome == 'skipped' else 0
            counts['unverified'] += unverified
            count -= corrected['archived'] + unverified
        counts[outcome] += count
        finished = max(finished, card['completed_at'] or '')
    if len(seen) != expected:
        return None
    if pending := counts['pending']:
        return 'requires_manual', f'仍有 {pending} 项媒体等待人工确认', None
    if counts['skipped'] == expected and source.get('moved') == 0 and not source.get('duplicate_recycled'):
        return 'skipped', f'本次已跳过 {expected} 项媒体，文件保留在原处', finished
    reasons = [f'{counts[key]} 项{label}' for key, label in (
        ('skipped', '已跳过'), ('deferred', '暂不处理'), ('expired', '确认已过期'), ('failed', '确认失败'),
        ('unverified', '归档位置待核实'),
    ) if counts[key]]
    if reasons:
        if counts['archived']:
            reasons.insert(0, f"{counts['archived']} 项已归档")
        return 'partial', '、'.join(reasons) + '，请核对整理日志', finished
    return None  # 全部成功仍由原有归档凭据和清理流程结算。


def reconcile_download_confirmations(conn, *, token: str = '', run_id: int = 0) -> None:
    """确认、父运行回执与启动恢复共用写事务，只修正原整理阶段，不授予新的云端操作。"""
    from app.modules.organize_results import read_organize_source_stats
    from app.repositories import download_requests, media_subscriptions

    scope: str = ''
    params: tuple[str | int, ...] = ()
    if token:
        # 普通整源任务的确认无下载单，不扫描下载历史。仅按本次确认持有的请求主键定位。
        scope = (" AND d.id IN (SELECT j.value FROM organize_confirmations c, "
                 "json_each(CASE WHEN json_valid(c.payload_json) THEN c.payload_json END,'$.download_request_ids') j "
                 "WHERE c.token=? AND j.type='integer') "
                 "AND d.organize_task_id=(SELECT organize_task_id FROM organize_confirmations WHERE token=?)")
        params = (token, token)
    elif run_id:
        scope, params = ' AND d.organize_run_id=?', (run_id,)
    requests = conn.execute(
        "SELECT d.id,d.gy_target_dir,d.organize_task_id,d.organize_error,d.attention_cleared_at,t.result "
        "FROM download_requests d JOIN task_runs t ON t.id=d.organize_run_id "
        "WHERE d.organize_status='requires_manual' AND d.organize_started=1 AND d.gy_isolated=1 "
        "AND d.gy_target_dir NOT IN ('','0') "
        "AND d.gy_status='completed' AND d.targets IN ('guangya','both') "
        "AND d.status IN ('completed','manual_review','submitted','downloading') "
        "AND d.organize_task_id<>'' AND t.task_name='guangya_organize' AND t.status IN ('success','partial')"
        + scope + " AND NOT EXISTS (SELECT 1 FROM download_requests other "
        "WHERE other.gy_isolated=1 AND other.gy_target_dir=d.gy_target_dir AND other.id<>d.id)", params,
    ).fetchall()
    for row in requests:
        source = read_organize_source_stats(row['result'], task_id=row['organize_task_id'], source_id=row['gy_target_dir'])
        progress = _confirmation_progress(conn, row, source)
        if progress is None:
            continue
        status, message, finished = progress
        if not finished and message == row['organize_error']:
            continue
        stamp = db.now()
        conn.execute(
            "UPDATE download_requests SET organize_status=?,organize_error=?,organize_finished_at=?,organize_next_retry_at=NULL,"
            "updated_at=COALESCE(?,updated_at),"
            "gy_staging_cleanup_error=CASE WHEN ? IS NOT NULL AND gy_staging_cleanup_status='retained' "
            "AND gy_staging_cleanup_error=? THEN ? ELSE gy_staging_cleanup_error END WHERE id=?",
            (status, message, finished, stamp if token else None, finished, download_requests.STAGING_AWAITING_CONFIRMATION,
             download_requests.STAGING_RETAINED_ON_SKIP if status == 'skipped' else '未完成全部归档，已保留原目录',
             row['id']),
        )
        media_subscriptions._sync_media_download_admissions_conn(conn, row['id'], stamp)
        if token and finished and not row['attention_cleared_at']:
            download_requests.refresh_staging_notification_conn(conn, row['id'], stamp)


def enqueue_confirmation_cleanup(conn, *, token: str, timestamp: str) -> int | None:
    """主 facade 原子挂钩；仅使用传入连接，调用方提交/回滚，异常不可吞。"""
    confirmation = conn.execute(
        "SELECT c.* FROM organize_confirmations c WHERE c.token=? AND c.status='completed' "
        'AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer '
        'WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)', (token,),
    ).fetchone()
    if confirmation is None or not _success(confirmation['result_json']):
        return None
    payload = _object(confirmation['payload_json'])
    owners = requests_for_download_confirmation(payload, conn=conn)
    if len(owners) != 1 or not _eligible(owners[0]):
        return None
    row = owners[0]
    stats = _object(confirmation['result_json'])
    recycled = stats.get('duplicate_recycled', 0)
    if row.get('gy_staging_cleanup_status') == 'completed' or (
        row.get('gy_staging_cleanup_status') == 'skipped' and not (type(recycled) is int and recycled > 0)
    ):
        return None
    identity = staging_identity_snapshot(row)
    # 执行时收窄过的授权不可被后台当前配置放大（含 Agent clean_title）。
    if 'download_staging_identity' in stats:
        before = stats['download_staging_identity']
        if not isinstance(before, dict) or not same_staging_identity(row, before):
            return None
    candidates = payload.get('candidates') or []
    agent_clean = (
        confirmation['confirmation_actor'] == 'agent' and isinstance(candidates, list)
        and any(isinstance(item, dict) and item.get('provider') == 'clean_title' for item in candidates)
    )
    # 早期自动清洗未持久化策略但不曾授权删除；新执行明确记录 cleanup_empty。
    # 不因当前开关开启而给旧成功票据补发删除权限。
    cleanup_policy = stats.get('download_staging_policy') or ('retained' if agent_clean else '')
    identity['_cleanup_disabled'] = (
        cleanup_policy == 'retained'
        or (isinstance(payload.get('rules'), dict) and payload['rules'].get('clean_empty') is False)
    )
    conn.execute(
        'INSERT INTO download_staging_reconcile '
        '(confirmation_id,request_id,identity_json,result_json,status,created_at,updated_at) '
        "VALUES(?,?,?,?,'pending',?,?) ON CONFLICT(confirmation_id) DO NOTHING",
        (int(confirmation['id']), int(row['id']), json.dumps(identity, ensure_ascii=False),
         str(confirmation['result_json']), timestamp, timestamp),
    )
    return int(conn.execute(
        'SELECT id FROM download_staging_reconcile WHERE confirmation_id=?', (int(confirmation['id']),),
    ).fetchone()['id'])


def reorganized_source_evidence(source_id: str, *, conn=None) -> list[dict]:
    """完整来源的最新成员事实；缺明细/新失败绝不回退到旧成功。"""
    with (nullcontext(conn) if conn is not None else db.get_conn()) as connection:
        rows = [dict(row) for row in connection.execute(
            "SELECT l.id AS log_id,l.version AS log_version,l.file_id AS primary_file_id,"
            "l.source_dir_id,l.status AS log_status,l.operation_type,l.legacy_incomplete,i.* "
            "FROM organize_log l LEFT JOIN organize_log_items i ON i.log_id=l.id "
            "WHERE l.source='guangya' AND l.file_id IN "
            "(SELECT file_id FROM organize_log WHERE source='guangya' AND source_dir_id=?) "
            "AND l.id=(SELECT MAX(newer.id) FROM organize_log newer "
            "WHERE newer.source='guangya' AND newer.file_id=l.file_id) ORDER BY l.id,i.id",
            (source_id,),
        )]
    if not rows or any(
        row['source_dir_id'] != source_id or row['log_status'] != 'success'
        or row['legacy_incomplete'] or row['operation_type'] not in ('organize', 'reorganize')
        or not row['id'] or not row['file_id'] or row['status'] != 'success'
        or not row['original_parent_id'] or not row['target_parent_id']
        or row['current_parent_id'] != row['target_parent_id']
        or row['current_parent_id'] == row['original_parent_id']
        or not row['target_name'] or row['current_name'] != row['target_name']
        or int(row['size'] or 0) <= 0 or not row['etag']
        for row in rows
    ):
        return []
    for log_id in {row['log_id'] for row in rows}:
        videos = [row for row in rows if row['log_id'] == log_id and row['role'] == 'video']
        if len(videos) != 1 or videos[0]['file_id'] != videos[0]['primary_file_id']:
            return []
    return rows


def can_verify_reorganized_request(row: dict) -> bool:
    """显式纠正仍须核实整棵目录；不接管只下载、从未执行整理的任务。"""
    from app.repositories.download_requests import download_organize_was_skipped

    status, started = row['organize_status'], int(row.get('organize_started') or 0)
    return (status in ('failed', 'partial') or download_organize_was_skipped(row)
            or (status in ('completed', 'requires_manual') and started < 0))


def _recover_reorganized_request(conn, recovery: dict, *, source_ids: list[str]) -> bool:
    """仅接受人工写入后的远端全量核验；请求和成员在同一事务内再次 CAS。"""
    expected = recovery['request']
    source_id = str(expected['gy_target_dir'])
    if source_id not in source_ids:
        return False
    owners = list_staging_cleanup_requests(source_id=source_id, conn=conn)
    if len(owners) != 1 or owners[0] != expected:
        return False
    row = owners[0]
    # 不放宽后台 _eligible：只有此显式纠偏入口可恢复失败，取消/未知删除仍冻结。
    if (not can_verify_reorganized_request(row)
            or not _eligible({**row, 'organize_started': 1, 'organize_status': 'completed'})):
        return False
    evidence = reorganized_source_evidence(source_id, conn=conn)
    if not evidence or evidence != recovery['members']:
        return False
    confirmations = conn.execute(
        "SELECT c.* FROM organize_confirmations c WHERE json_valid(c.payload_json) "
        "AND CAST(json_extract(c.payload_json,'$.source_dir_id') AS TEXT)=? "
        "AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)", (source_id,),
    ).fetchall()
    for confirmation in confirmations:
        if confirmation['status'] in ('queued', 'running'):
            return False
        payload = _object(confirmation['payload_json'])
        bindings = requests_for_download_confirmation(payload, conn=conn)
        files, companions = payload.get('files'), payload.get('companions', [])
        if (len(bindings) != 1 or not same_staging_identity(bindings[0], row)
                or not isinstance(files, list) or not files or not isinstance(companions, list)):
            return False
        for item in [*files, *companions]:
            if not isinstance(item, dict) or not any(
                proof['file_id'] == item.get('file_id')
                and proof['original_parent_id'] == item.get('parent_id')
                and (item.get('size') is None or proof['size'] == item['size'])
                and (not item.get('etag') or str(proof['etag']).lower() == str(item['etag']).lower())
                for proof in evidence
            ):
                return False
    if organize_history_repo.has_unresolved_delete_audits([source_id], parent_ids=[source_id], conn=conn):
        return False
    # BEGIN IMMEDIATE 已锁住读快照；仍明确带上原业务状态，不把历史成功当复活权限。
    changed = conn.execute(
        "UPDATE download_requests SET organize_started=1,organize_status='completed',"
        "organize_error='',organize_finished_at=?,updated_at=? "
        "WHERE id=? AND status=? AND organize_status=? AND organize_started=? "
        "AND organize_task_id=? AND gy_target_dir=? AND COALESCE(attention_cleared_at,'')=''",
        (db.now(), db.now(), int(row['id']), row['status'], row['organize_status'],
         row['organize_started'], row['organize_task_id'], source_id),
    )
    return changed.rowcount == 1


def discover_legacy_confirmation_cleanup(*, limit: int = _MAX_BATCH) -> int:
    """按下载 ID 游标有界补建旧终态意图；不从名称猜关联，也不更新下载终态。"""
    from app.repositories.organize_history import reconcile_reorganized_confirmations

    limit = max(1, min(limit, _MAX_BATCH))
    with db.get_conn() as conn:
        conn.execute('BEGIN IMMEDIATE')
        saved = conn.execute('SELECT value FROM settings_kv WHERE key=?', (LEGACY_CURSOR_KEY,)).fetchone()
        try:
            cursor = max(0, int(saved['value'])) if saved else 0
        except (TypeError, ValueError):
            cursor = 0
        rows = conn.execute(
            "SELECT id,gy_target_dir FROM download_requests WHERE id>? AND gy_isolated=1 "
            f"AND {_GUANGYA_FOLLOWUP_ALLOWED_SQL} "
            "AND organize_status IN ('completed','requires_manual') "
            "AND COALESCE(gy_staging_cleanup_status,'') IN ('','pending','retained') "
            "ORDER BY id LIMIT ?", (cursor, limit),
        ).fetchall()
        created = 0
        timestamp = db.now()
        latest_by_source: dict[str, str] = {}
        source_ids = list(dict.fromkeys(str(row['gy_target_dir']) for row in rows))
        if source_ids:
            created += len(reconcile_reorganized_confirmations(source_ids, conn=conn))
            placeholders = ','.join('?' for _ in source_ids)
            source_expression = (
                "CASE WHEN json_valid(c.payload_json) THEN "
                "CAST(json_extract(c.payload_json,'$.source_dir_id') AS TEXT) END"
            )
            # 按整数主键倒序流式扫描；status/updated_at 索引会引入整段排序，
            # 使下方的提前结束无法避免旧历史扫描。newer 的指纹索引仍可使用。
            confirmations = conn.execute(
                f"SELECT c.token,{source_expression} AS source_id "
                "FROM organize_confirmations c NOT INDEXED WHERE c.status='completed' "
                f"AND {source_expression} IN ({placeholders}) "
                'AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer '
                'WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id) '
                'ORDER BY c.id DESC', source_ids,
            )
            try:
                for confirmation in confirmations:
                    latest_by_source.setdefault(str(confirmation['source_id']), str(confirmation['token']))
                    # 倒序首条即各来源的最新卡。全部找到便结束游标，不能
                    # 为减少SQL次数而把更早的整段历史继续扫描/传回Python。
                    if len(latest_by_source) == len(source_ids):
                        break
            finally:
                confirmations.close()
        # 只批量化历史查找；新旧确认仍进入同一个终态入队器，重新校验唯一
        # 下载归属与全部最新卡。多请求复用同一来源时也不重复执行相同入队。
        tokens = dict.fromkeys(latest_by_source.get(str(row['gy_target_dir'])) for row in rows)
        for token in tokens:
            if token:
                before = conn.total_changes
                enqueue_confirmation_cleanup(conn, token=token, timestamp=timestamp)
                created += int(conn.total_changes > before)
        db.kv_set_conn(conn, LEGACY_CURSOR_KEY, str(rows[-1]['id'] if rows else 0), timestamp=timestamp)
    return created


def list_due_cleanup_intents(*, limit: int = _MAX_BATCH, confirmation_token: str = '') -> list[dict]:
    params: list = [db.now()]
    where = ''
    if confirmation_token:
        where = ' AND c.token=?'
        params.append(confirmation_token)
    params.append(max(1, min(limit, _MAX_BATCH)))
    with db.get_conn() as conn:
        rows = conn.execute(
            'SELECT q.* FROM download_staging_reconcile q JOIN organize_confirmations c ON c.id=q.confirmation_id '
            "WHERE q.status IN ('pending','retry') AND q.next_attempt_at<=?" + where +
            ' ORDER BY q.next_attempt_at,q.id LIMIT ?', params,
        ).fetchall()
    return [dict(row) for row in rows]


def validate_cleanup_intent(job: dict) -> tuple[dict | None, str]:
    """重新确认绑定与全部最新确认；返回 waiting 可退避，其余错误必须 fail closed。"""
    with db.get_conn() as conn:
        confirmation = conn.execute(
            'SELECT c.* FROM organize_confirmations c WHERE c.id=? '
            'AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer '
            'WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)', (job['confirmation_id'],),
        ).fetchone()
        if (confirmation is None or confirmation['status'] != 'completed'
                or not _success(job['result_json']) or not _success(confirmation['result_json'])):
            return None, '确认已变化、失败或成功证据不足，停止自动收尾'
        recycled = _object(job['result_json']).get('duplicate_recycled', 0)
        if type(recycled) is int and recycled > 0:
            current_recycled = _object(confirmation['result_json']).get('duplicate_recycled', 0)
            if type(current_recycled) is not int or current_recycled != recycled:
                return None, '确认的文件回收成功事实已变化，停止自动收尾'
        owners = requests_for_download_confirmation(_object(confirmation['payload_json']), conn=conn)
        expected = _object(job['identity_json'])
        if (len(owners) != 1 or int(owners[0]['id']) != int(job['request_id'])
                or not same_staging_identity(owners[0], expected) or not _eligible(owners[0])):
            return None, '下载身份、唯一归属或状态已变化；未知删除、取消及已清除请求不自动重试'
        row = owners[0]
        summary = staging_confirmation_summary(str(row['gy_target_dir']), conn=conn)
        if not summary['total'] or summary['failed']:
            return None, '同源确认存在失败、取消或过期事项，停止自动收尾'
        if summary['pending']:
            return None, 'waiting'
        row['_cleanup_disabled'] = expected.get('_cleanup_disabled') is True
        return row, ''


def _delay(attempt: int) -> int:
    return min(3600, 30 * (2 ** min(max(0, attempt - 1), 7)))


def defer_cleanup_intent(job: dict, *, error: str) -> bool:
    """CAS 退避也用作尝试前检查点；进程中断后无需抢救 running/lease。"""
    attempt = int(job['attempt_count']) + 1
    timestamp = db.now()
    next_at = (datetime.fromisoformat(timestamp) + timedelta(seconds=_delay(attempt))).strftime('%Y-%m-%d %H:%M:%S')
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE download_staging_reconcile SET status='retry',attempt_count=?,next_attempt_at=?,last_error=?,updated_at=? "
            "WHERE id=? AND status=? AND attempt_count=? AND next_attempt_at=?",
            (attempt, next_at, error[:500], timestamp, int(job['id']), job['status'],
             job['attempt_count'], job['next_attempt_at']),
        )
    if cur.rowcount != 1:
        return False
    job.update(status='retry', attempt_count=attempt, next_attempt_at=next_at)
    return True


def finish_cleanup_intent(job: dict, *, status: str, error: str = '') -> bool:
    if status not in ('retry', 'completed', 'retained', 'blocked'):
        raise ValueError('非法确认收尾状态')
    with db.get_conn() as conn:
        cur = conn.execute(
            'UPDATE download_staging_reconcile SET status=?,last_error=?,updated_at=? '
            "WHERE id=? AND status=? AND attempt_count=? AND next_attempt_at=?",
            (status, error[:500], db.now(), int(job['id']), job['status'],
             job['attempt_count'], job['next_attempt_at']),
        )
    return cur.rowcount == 1
