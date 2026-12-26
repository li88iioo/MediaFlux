let organizeRequestSerial = 0;
let overviewRequestSerial = 0;
let organizePage = 1; // 最近请求的页，供刷新重试。
let displayedOrganizePage = 1;
const ORGANIZE_LOG_PAGE_SIZE = 20;
let runtimeSource = null, runtimePaused = false, runtimeLines = [], runtimeOffset = 0, runtimeStreamId = '', runtimeCheckpoint = '', runtimeGeneration = 0;
let runtimeHistoryNotice = '';
let runtimeRequestSerial = 0, runtimeReconnectTimer = null, runtimeClearPending = false;
let organizeDetail = null, selectedOrganizeCandidate = null;
let organizePreview = null;
let organizePositionPreviewTimer = null;
let organizeRows = [], selectedOrganizeLogs = new Map();
let batchCorrection = null, batchCorrectionSession = 0, organizeDetailSerial = 0, organizeSearchSerial = 0;
let onOrganizeDetailClose = null;
const organizeModal = createAppModal(document.getElementById('organizeDetailModal'), {
    onRequestClose: ({close}) => {
        const onClose = onOrganizeDetailClose;
        onOrganizeDetailClose = null;
        invalidateBatchCorrection();
        close();
        onClose?.();
    },
});

function api(path, opts={}) { return fetch(path, {headers:{'Content-Type':'application/json'}, ...opts}); }
function _esc(v) { const d=document.createElement('div'); d.textContent=v==null?'':String(v); return d.innerHTML; }
function _attr(v) { return _esc(v).replaceAll('\"','&quot;').replaceAll("'",'&#39;'); }

const orgStatusMap = {success:['成功','done'], failed:['失败','failed'], skipped:['跳过','paused'], manual:['待确认','paused'], processing:['处理中','running'], reverted:['已回退','running'], interrupted:['操作中断','failed'], reorganizing:['重新整理中','running'], returning:['送回中','running'], reverting:['回退中','running'], deleting:['移入回收站中','running'], deleted:['已移入回收站','done'], confirmed:['已确认','done'], partial_failed:['部分失败','failed'], revert_failed:['回退失败','failed']};

function lockElementHeight(element) {
    if (!element) return () => {};
    const height = element.getBoundingClientRect().height;
    if (height > 0) element.style.minHeight = `${Math.ceil(height)}px`;
    return () => requestAnimationFrame(() => requestAnimationFrame(() => { element.style.minHeight = ''; }));
}

function animateLogSummary(values) {
    Object.entries(values).forEach(([id, value]) => {
        const target = document.getElementById(id);
        if (!target) return;
        if (window.MFAnim) window.MFAnim.countUp(target, value, {duration: 0.6});
        else target.textContent = String(value);
    });
}

function switchTab(tab) {
    activeTab = displayLogTab(tab);
    if (activeTab === 'runtime') startRuntimeLogs(); else stopRuntimeLogs();
    window.history.replaceState(history.state, '', `#${activeTab}`);
    refreshActive();
}

async function refreshActive() {
    const button=document.getElementById('refreshLogsBtn');
    if (activeTab !== 'organize' || button.disabled) return;
    button.disabled=true;
    button.setAttribute('aria-busy','true');
    button.classList.add('is-refreshing');
    try { await Promise.all([loadOverview(), loadOrganize()]); }
    finally {
        button.disabled=false;
        button.setAttribute('aria-busy','false');
        button.classList.remove('is-refreshing');
    }
}

const logRefreshStatus={overview:'',timeline:''};
function setLogRefreshStatus(source,message) {
    logRefreshStatus[source]=message;
    const refresh=document.getElementById('lastRefresh');
    refresh.textContent=Object.values(logRefreshStatus).filter(Boolean).join(' · ') || '—';
    refresh.title=logRefreshStatus.overview;
}

function loadOverview() {
    const requestSerial=++overviewRequestSerial;
    return api('/api/logs/overview').then(async response=>{
        const data=await response.json().catch(()=>({}));
        if(!response.ok)throw new Error(data.error||'概览读取失败');
        if(requestSerial!==overviewRequestSerial)return false;
        const overview=data.timeline||data.organize;
        if(!overview||typeof overview!=='object')throw new Error('概览响应无效');
        animateLogSummary({
            orgSuccess:Number(overview.success)||0,
            orgFailed:Number(overview.failed)||0,
            orgSkipped:Number(overview.skipped)||0,
            orgReverted:Number(overview.reverted)||0,
        });
        setLogRefreshStatus('overview','');
        return true;
    }).catch(error=>{
        if(requestSerial!==overviewRequestSerial)return false;
        setLogRefreshStatus('overview',`概览刷新失败 · ${error.message||'读取失败'}`);
        return false;
    });
}

function revealOrganizePagination() {
    const pagination=document.getElementById('organizePagination');
    pagination.classList.remove('is-initializing');
    pagination.setAttribute('aria-busy','false');
    pagination.removeAttribute('aria-hidden');
}

function currentOrganizeFilters() {
    return {
        origin: document.getElementById('orgOrigin').value || 'all',
        status: document.getElementById('orgStatus').value || '',
        q: document.getElementById('orgKeyword').value.trim(),
    };
}

function loadOrganize(page=organizePage,preserveSelection=false) {
    const requestSerial = ++organizeRequestSerial;
    organizePage=Math.max(1,Number(page)||1);
    const {origin,status,q} = currentOrganizeFilters();
    const params = [`page=${organizePage}`,`page_size=${ORGANIZE_LOG_PAGE_SIZE}`,`origin=${encodeURIComponent(origin)}`];
    if (status) params.push('status='+encodeURIComponent(status));
    if (q) params.push('q='+encodeURIComponent(q));
    return api('/api/logs/organize/timeline?'+params.join('&')).then(async response=>{
        const data=await response.json();
        if(!response.ok)throw new Error(data.error||'读取失败');
        if(requestSerial!==organizeRequestSerial)return;
        const rows=data.items||[];const pages=Number(data.pages)||0;const total=Number(data.total)||0;
        organizePage=Number(data.page)||organizePage;
        displayedOrganizePage=organizePage;
        document.getElementById('organizePageInfo').textContent=total?`共 ${total} 条 · 第 ${displayedOrganizePage} / ${pages} 页`:'共 0 条';
        document.getElementById('organizePrev').disabled=displayedOrganizePage<=1;
        document.getElementById('organizeNext').disabled=!pages||displayedOrganizePage>=pages;
        const body = document.getElementById('organizeList');
        const releaseHeight=lockElementHeight(body.closest('.table-wrap'));
        organizeRows=rows;
        if(preserveSelection){
            const keys=new Set(selectedOrganizeLogs.keys());
            selectedOrganizeLogs.clear();
            rows.filter(row=>row.actions?.batch&&keys.has(row.record_key)).forEach(row=>selectedOrganizeLogs.set(row.record_key,row));
        }else selectedOrganizeLogs.clear();
        body.innerHTML = rows.map(r=>{
            const st = orgStatusMap[r.status] || [r.raw_status||r.status, ''];
            const tmdbTag = r.tmdb_id ? `<span class="tag-mini" style="margin-left:6px;">${_esc(r.tmdb_id)}</span>` : '';
            const legacyTag = r.legacy_incomplete ? '<span class="tag-mini is-warning" style="margin-left:6px;">旧记录只读</span>' : '';
            const confirmationTag = r.confirmation_actor==='agent' ? '<span class="tag-mini is-agent-confirm" style="margin-left:6px;">Agent 确认</span>' : '';
            const cleanTitleTag = r.provider==='clean_title' ? '<span class="tag-mini is-warning" style="margin-left:6px;" title="仅清洗归档，未匹配完整元数据">清洗入库 · 无完整元数据</span>' : '';
            const originalDisplay = r.origin==='local' ? r.original_path : [r.original_path,r.original_name].filter(Boolean).join('/');
            const reason = r.error || r.warning || '';
            const skipReason = r.status==='skipped'&&r.error
                ? `<span class="organize-log-reason">跳过原因：${_esc(r.error)}</span>` : '';
            const reasonLabel = r.status==='manual' ? '待确认原因' : '说明';
            const reasonMarkup = skipReason || (reason ? `<span class="organize-log-reason">${reasonLabel}：${_esc(reason)}</span>` : '');
            const selectable = r.actions?.batch ? `<input type="checkbox" class="organize-row-select" data-key="${_esc(r.record_key)}" aria-label="选择光鸭整理日志 ${r.id}">` : '<span class="logs-origin-lock" title="本地记录只读汇总">—</span>';
            const action = r.actions?.detail ? `<button class="revert-btn detail-btn" data-id="${r.id}">详情</button>` : '<span class="text-muted">只读</span>';
            return `<tr data-origin="${_esc(r.origin)}">
                <td>${selectable}</td>
                <td><span class="logs-origin-badge is-${_esc(r.origin)}">${_esc(r.origin_label)}</span><small class="logs-origin-source" title="${_attr(r.source_label)}">${_esc(r.source_label)}</small></td>
                <td class="path-cell-long" title="${_attr(originalDisplay)}"><span>${_esc(originalDisplay||'-')}${tmdbTag}${legacyTag}${confirmationTag}${cleanTitleTag}</span>${reasonMarkup}</td>
                <td class="path-cell-long" title="${_attr(r.new_path)}">${_esc(r.new_path||'-')}</td>
                <td><span class="status-pill ${st[1]}" title="${_attr(r.raw_status||'')}">${_esc(st[0])}</span></td>
                <td class="text-muted">${_esc(r.updated_at||r.created_at||'-')}</td>
                <td>${action}</td>
            </tr>`;
        }).join('') || '<tr><td colspan="7" class="table-empty">暂无整理日志</td></tr>';
        body.querySelectorAll('.organize-row-select').forEach(input=>{
            input.checked=selectedOrganizeLogs.has(input.dataset.key);
            input.addEventListener('change',()=>toggleOrganizeSelection(input.dataset.key,input.checked));
        });
        body.querySelectorAll('.detail-btn').forEach(btn=>{
            btn.addEventListener('click', ()=>openOrganizeDetail(parseInt(btn.dataset.id,10),btn));
        });
        updateOrganizeBatchState();
        setLogRefreshStatus('timeline','更新于 '+new Date().toLocaleTimeString());
        revealOrganizePagination();
        releaseHeight();
    }).catch(error=>{
        if(requestSerial!==organizeRequestSerial)return;
        const hasRows=organizeRows.length>0;
        setLogRefreshStatus('timeline',`明细刷新失败 · ${error.message||'读取失败'}${hasRows?' · 已保留上次结果':''}`);
        if(!hasRows)document.getElementById('organizeList').innerHTML='<tr><td colspan="7" class="table-empty">读取失败，请稍后重试</td></tr>';
    });
}

function toggleOrganizeSelection(recordKey,checked){const row=organizeRows.find(item=>item.record_key===recordKey&&item.actions?.batch);if(!row)return;if(checked&&selectedOrganizeLogs.size>=50&&!selectedOrganizeLogs.has(recordKey)){_setOrganizeBatchState('单次最多选择 50 条日志','error');return;}if(checked)selectedOrganizeLogs.set(recordKey,row);else selectedOrganizeLogs.delete(recordKey);updateOrganizeBatchState();}
document.getElementById('organizePrev').addEventListener('click',()=>loadOrganize(displayedOrganizePage-1));
document.getElementById('organizeNext').addEventListener('click',()=>loadOrganize(displayedOrganizePage+1));
function updateOrganizeBatchState(){
    const count=selectedOrganizeLogs.size;
    const selectable=organizeRows.filter(row=>row.actions?.batch);
    document.getElementById('organizeBatchCount').textContent=`当前页已选 ${count} 条光鸭记录`;
    const busy=organizeBatchSkipPending||organizeBatchDeletePending;
    ['organizeBatchRenameBtn','organizeBatchRevertBtn'].forEach(id=>document.getElementById(id).disabled=busy||count<2||count>50);
    document.getElementById('organizeBatchDeleteBtn').disabled=busy||count<1||count>50;
    document.getElementById('organizeBatchSkipBtn').disabled=busy||![...selectedOrganizeLogs.values()].some(row=>row.status==='manual');
    document.querySelectorAll('.organize-row-select').forEach(input=>{input.disabled=organizeBatchSkipPending||(!input.checked&&count>=50);});
    const all=selectable.length>0&&selectable.every(row=>selectedOrganizeLogs.has(row.record_key));
    document.getElementById('organizeSelectAll').checked=all;
    document.getElementById('organizeSelectAll').indeterminate=count>0&&!all;
    document.getElementById('organizeSelectAll').disabled=organizeBatchSkipPending;
}
function _setOrganizeBatchState(message,type=''){const el=document.getElementById('organizeBatchState');el.textContent=message||'';el.className='inline-save-state'+(type?' is-'+type:'');}
document.getElementById('organizeSelectAll').addEventListener('change',event=>{const checked=event.currentTarget.checked;let remaining=Math.max(0,50-selectedOrganizeLogs.size);document.querySelectorAll('.organize-row-select').forEach(input=>{if(checked&&!input.checked&&remaining<=0)return;input.checked=checked;if(checked&&!selectedOrganizeLogs.has(input.dataset.key))remaining--;toggleOrganizeSelection(input.dataset.key,checked);});});
let organizeBatchTaskSerial=0,organizeBatchDeletePending=false,organizeBatchSkipPending=false;
// 与 Telegram 每组的终止按钮一致：按日志所属待确认组跳过，文件保持原位，同组日志一并结束。
async function skipOrganizeLogs(logIds){
    const response=await api('/api/logs/organize/batch/skip',{method:'POST',body:JSON.stringify({log_ids:logIds})});
    const data=await response.json();
    if(!response.ok)throw new Error(data.error||'跳过失败，请刷新后重试');
    const failed=(data.items||[]).filter(item=>!item.skipped);
    return {items:data.items||[],failed,
        message:`已跳过 ${data.skipped||0} 条待确认日志，文件保持原位${failed.length?`；${failed.length} 条未跳过：${failed[0].error||'状态已变化'}`:''}。以后重新执行整理时仍会再次识别。`};
}
async function runOrganizeBatchSkip(){
    if(organizeBatchSkipPending||organizeBatchDeletePending)return;
    const rows=[...selectedOrganizeLogs.values()].filter(row=>row.status==='manual');
    if(!rows.length)return;
    organizeBatchSkipPending=true;updateOrganizeBatchState();
    try{
        const confirmed=await appConfirm({title:'批量跳过待确认',message:`将结束 ${rows.length} 条待确认日志所属的确认组：文件保持原位，日志标记为“跳过”，不会移动或删除任何文件。同组的其他日志会一并结束；以后重新执行整理时仍会再次识别。`,confirmText:'批量跳过',trigger:document.getElementById('organizeBatchSkipBtn')});
        if(!confirmed)return;
        _setOrganizeBatchState('正在跳过所选待确认…');
        const {items,failed,message}=await skipOrganizeLogs(rows.map(row=>row.id));
        const skipped=new Set(items.filter(item=>item.skipped).map(item=>item.log_id));
        for(const [key,row] of selectedOrganizeLogs)if(skipped.has(row.id))selectedOrganizeLogs.delete(key);
        _setOrganizeBatchState(message,failed.length?'error':'success');
        await Promise.all([loadOverview(),loadOrganize(organizePage,true)]);
    }catch(error){_setOrganizeBatchState(error.message||'跳过失败，请刷新后重试','error');}
    finally{organizeBatchSkipPending=false;updateOrganizeBatchState();}
}
async function runOrganizeBatch(action){
    if(organizeBatchSkipPending||organizeBatchDeletePending)return;
    if(action==='reorganize'){await openBatchCorrection();return;}
    const deleting=action==='delete';
    const rows=[...selectedOrganizeLogs.values()];
    if(rows.length<(deleting?1:2)||rows.length>50)return;
    const movieRows=rows.filter(row=>row.media_type!=='tv');
    if(action==='revert'&&movieRows.length){_setOrganizeBatchState(`批量操作仅支持剧集，已混入 ${movieRows.length} 条电影或未知类型日志`,'error');return;}
    const labels={revert:'批量回退最近操作',delete:'将所选媒体组及相关空目录移入光鸭回收站'};
    let serial;
    if(deleting){organizeBatchDeletePending=true;updateOrganizeBatchState();}
    try{
        const confirmed=await appConfirm({title:deleting?'批量移入光鸭回收站':'确认剧集批量操作',message:`${labels[action]}，共 ${rows.length} 条日志。${deleting?'媒体回收后清理移空的直接父目录；属于已完成下载任务的，还会清理已确认归属的空暂存目录，直到该任务的 MF 目录。其他文件、非空目录、公共下载目录、来源根和归档根会保留。可在光鸭回收站恢复。':''}`,confirmText:deleting?'移入回收站':'开始执行',danger:deleting,verifyText:deleting?'DELETE':'',verifyLabel:'输入 DELETE 确认批量移入回收站'});
        if(!confirmed)return;
        serial=++organizeBatchTaskSerial;
        const entries=rows.map(row=>({log_id:row.id,expected_version:row.version,operation_token:_operationToken()}));
        _setOrganizeBatchState('批量操作已提交，正在执行...');
        const response=await api('/api/logs/organize/batch',{method:'POST',body:JSON.stringify({action,entries,confirm:deleting?'DELETE':''})});
        const data=await response.json();
        if(!response.ok)throw new Error(data.error||'批量操作提交失败');
        const task=await waitOrganizeTask(data.task_id,null,null,deleting);
        if(serial!==organizeBatchTaskSerial)return;
        const completed=Array.isArray(task.result?.completed)?task.result.completed:[];
        const failed=Array.isArray(task.result?.failed)?task.result.failed:[];
        const warnings=Array.isArray(task.result?.warnings)?task.result.warnings:[];
        const warningText=warnings.length?`；${warnings.join('；')}`:'';
        const details=failed.map(item=>`${item.log_id!==undefined?`#${item.log_id} `:''}${item.error||item.message||'执行失败'}`).join('；');
        if(deleting){
            const outcomes=batchOutcomeMap({completed,failed});
            const successful=rows.filter(row=>outcomes.get(String(row.id))?.status==='success').length;
            const missing=rows.filter(row=>!outcomes.has(String(row.id))).length;
            const files=task.result?.deleted;
            const directories=task.result?.empty_dirs_cleaned;
            const hasCounts=Number.isInteger(files)&&files>=0&&Number.isInteger(directories)&&directories>=0;
            const receipt=hasCounts?`回收 ${files} 个文件、${directories} 个空目录`:'回收数量未返回，请核对日志';
            const failure=organizeTaskFailure(task,true);
            _setOrganizeBatchState(`批次完成，${successful} 条成功${failed.length?`，${failed.length} 条失败：${details}`:''}；${receipt}${missing?`；${missing} 条缺少执行结果，请刷新日志核实`:''}${failure?`；${failure}`:''}${warningText}`,failed.length||missing||failure||warnings.length||!hasCounts?'error':'success');
            return;
        }
        if(failed.length){
            _setOrganizeBatchState(`批次完成，${failed.length} 条失败：${details}${warningText}`,'error');
        }else _setOrganizeBatchState(`批次完成，共处理 ${rows.length} 条${warningText}`,warnings.length?'error':'success');
    }catch(error){if(serial===undefined||serial===organizeBatchTaskSerial)_setOrganizeBatchState(error.message,'error');}
    finally{if(deleting){organizeBatchDeletePending=false;updateOrganizeBatchState();}}
}

function invalidateBatchCorrection(){
    organizeDetailSerial++;
    organizeSearchSerial++;
    resetOrganizeCandidates();
    invalidateOrganizePreview();
    const state=batchCorrection;
    if(!state)return;
    state.active=false;
    state.previewSerial++;
    state.searchSerial++;
    batchCorrection=null;
    batchCorrectionSession++;
    const modal=document.getElementById('organizeDetailModal');
    modal.classList.remove('is-batch-correction');
    document.getElementById('organizeBatchActions').hidden=true;
    document.querySelector('.organize-single-actions').hidden=false;
    document.getElementById('organizeBatchSourceScope').hidden=true;
    document.getElementById('organizeBatchPreview').replaceChildren();
    document.getElementById('organizeBatchPreview').hidden=true;
    document.getElementById('organizeBatchExecuteBtn').disabled=true;
    document.getElementById('organizeBatchExecuteBtn').removeAttribute('aria-busy');
    document.getElementById('organizeEpisodeOverrideField').hidden=false;
    document.getElementById('organizePositionHelp').textContent='仅在原文件季号或集号不准确时覆盖；预览和实际整理使用同一值。';
    syncOrganizePositionFields();
}
function isBatchCorrectionSession(session){return Boolean(batchCorrection?.active&&batchCorrection.session===session);}
function clearBatchCorrectionPreview(message='',type=''){
    const state=batchCorrection;
    if(!state?.active)return;
    state.previewSerial++;
    state.preview=null;
    state.previewDigest='';
    state.executable=false;
    const box=document.getElementById('organizeBatchPreview');
    box.replaceChildren();
    box.hidden=true;
    const button=document.getElementById('organizeBatchExecuteBtn');
    button.disabled=true;
    button.removeAttribute('aria-busy');
    if(message)_setOrganizeState(message,type);
}
function syncBatchCorrectionMode(data){
    if(!batchCorrection?.active)return;
    const profile=organizeRecognitionProfile();
    const modal=document.getElementById('organizeDetailModal');
    modal.classList.add('is-batch-correction');
    document.getElementById('organizeDetailTitle').textContent='批量纠正识别';
    document.getElementById('organizeBatchCancelBtn').textContent='取消';
    document.getElementById('organizeBatchActions').hidden=false;
    document.querySelector('.organize-single-actions').hidden=true;
    document.getElementById('organizeBatchExecuteBtn').disabled=true;
    document.getElementById('organizeCorrectionPanel').hidden=false;
    document.getElementById('organizeBatchSourceScope').hidden=false;
    document.getElementById('organizeBatchPreview').hidden=true;
    document.getElementById('organizeTmdbQuery').value='';
    document.getElementById('organizeTmdbYear').value='';
    document.getElementById('organizeTmdbType').value=profiledBatchMediaType(data);
    document.getElementById('organizeSeasonOverride').value='';
    document.getElementById('organizeEpisodeOverride').value='';
    document.getElementById('organizeEpisodeOverrideField').hidden=true;
    document.getElementById('organizePositionHelp').textContent='留空将保留每条文件各自识别出的季集；填写季号只覆盖季号，不共享集号。';
    syncOrganizeRecognitionFields();
    syncOrganizePositionFields();
    const scope=document.getElementById('organizeBatchSourceScope');
    scope.classList.toggle('is-nsfw',Boolean(profile.nsfw_only));
    scope.textContent=profile.nsfw_only?`NSFW · ${profile.label||'MetaTube'}`:`来源 · ${profile.label||'TMDB'}`;
    scope.title=profile.nsfw_only
        ? '候选按首条 NSFW 专用来源策略搜索；每条日志仍由服务端校验来源与完整快照，不会绕过来源限制。'
        : '候选搜索使用首条日志来源策略；每条日志仍由服务端校验自己的来源规则与完整快照，不会隐式放行混合来源。';
    const subtitle=document.getElementById('organizeDetailSubtitle');
    subtitle.textContent=`${batchCorrection.rows.length} 条日志 · 统一作品身份`;
    subtitle.title=`首条记录：${data.original_name||data.title||`日志 #${data.id}`}；候选搜索受该来源识别策略约束`;
    window.renderLucideIcons?.(modal);
}
function profiledBatchMediaType(data){
    if(organizeRecognitionProfile().nsfw_only)return 'movie';
    const values=[data?.release_parse?.media_type,data?.media_type];
    return values.find(value=>value==='tv'||value==='movie')||'tv';
}
async function openBatchCorrection(rows=[...selectedOrganizeLogs.values()], trigger=document.getElementById('organizeBatchRenameBtn'), firstDetail=null){
    if(rows.length<2||rows.length>50){_setOrganizeBatchState('批量纠正识别需选择 2–50 条日志','error');return;}
    invalidateBatchCorrection();
    const session=++batchCorrectionSession;
    batchCorrection={
        active:true,session,rows,
        entries:rows.map(row=>({log_id:row.id,expected_version:row.version??null,operation_token:_operationToken(),
            ...(row.confirmation_id?{confirmation_id:row.confirmation_id}:{})})),
        preview:null,previewDigest:'',previewSerial:0,searchSerial:0,
        executable:false,confirming:false,executing:false,executed:false,candidate:null,
    };
    const modal=document.getElementById('organizeDetailModal');
    modal.classList.add('is-batch-correction');
    document.getElementById('organizeDetailTitle').textContent='批量纠正识别';
    document.getElementById('organizeBatchCancelBtn').textContent='取消';
    document.getElementById('organizeDetailSubtitle').textContent='正在读取首条日志的来源识别策略…';
    document.getElementById('organizeSafetyNotice').hidden=true;
    document.getElementById('organizeDetailSummary').replaceChildren();
    document.getElementById('organizeCorrectionPanel').hidden=true;
    document.getElementById('organizeBatchSourceScope').hidden=true;
    document.getElementById('organizeBatchSourceScope').removeAttribute('title');
    document.getElementById('organizeBatchSourceScope').classList.remove('is-nsfw');
    document.getElementById('organizeBatchPreview').replaceChildren();
    document.getElementById('organizeBatchPreview').hidden=true;
    document.getElementById('organizeTmdbCandidates').replaceChildren();
    document.getElementById('organizeBatchActions').hidden=false;
    document.querySelector('.organize-single-actions').hidden=true;
    document.getElementById('organizeBatchExecuteBtn').disabled=true;
    organizeModal.open(trigger);
    _setOrganizeState('正在读取首条日志详情与来源策略…');
    try{
        const data=firstDetail||await readOrganizeDetail(rows[0].id);
        if(!isBatchCorrectionSession(session))return;
        data.allowed_actions=data.allowed_actions||{};
        _renderOrganizeDetail(data);
        syncBatchCorrectionMode(data);
        _setOrganizeState('请选择正确作品，或输入 TMDB ID 生成候选；预览前不会执行云盘操作');
    }catch(error){
        if(isBatchCorrectionSession(session))_setOrganizeState(error.message||'批量纠正初始化失败','error');
    }
}
function resetOrganizeCandidates(){
    clearTimeout(organizePositionPreviewTimer);
    selectedOrganizeCandidate=null;
    document.getElementById('organizeTmdbCandidates').replaceChildren();
}
function invalidateOrganizeSearchInputs(){
    const message='搜索条件已更改，请重新搜索并选择候选';
    resetOrganizeCandidates();
    if(batchCorrection?.active){
        batchCorrection.searchSerial++;
        clearBatchCorrectionPreview(message);
    }else{
        organizeSearchSerial++;
        invalidateOrganizePreview(message);
    }
}
function batchCandidatePayload(candidate=selectedOrganizeCandidate){
    if(!candidate)return null;
    const payload={
        media_type:candidate.media_type==='tv'?'tv':candidate.media_type==='movie'?'movie':document.getElementById('organizeTmdbType').value,
        provider:String(candidate.provider||'tmdb').toLowerCase(),
        external_id:String(candidate.external_id||candidate.tmdb_id||''),
    };
    if(candidate.tmdb_id!==undefined&&candidate.tmdb_id!==null&&candidate.tmdb_id!=='')payload.tmdb_id=String(candidate.tmdb_id);
    if(candidate.title)payload.title=String(candidate.title);
    if(candidate.year!==undefined&&candidate.year!==null&&candidate.year!=='')payload.year=candidate.year;
    if(payload.media_type==='tv'){
        const season=document.getElementById('organizeSeasonOverride').value.trim();
        if(season!=='')payload.season=Number(season);
    }
    return payload;
}
function invalidateOrganizePreview(message='',type=''){
    organizePreview=null;
    organizePreviewSequence++;
    const button=document.getElementById('organizeReorganizeBtn');
    button.disabled=true;
    const box=document.getElementById('organizeNamingPreview');
    box.replaceChildren();
    box.hidden=true;
    if(message)_setOrganizeState(message,type);
}
function batchPreviewPosition(item){
    return _formatReleasePosition({season:item?.season,episode:item?.episode});
}
function batchPreviewTarget(item){
    const directory=String(item?.target_path||'').replace(/\/+$/,'');
    const name=String(item?.file_name||'');
    return directory&&name?`${directory}/${name}`:'—';
}
function renderBatchCorrectionPreview(data,state=batchCorrection,outcomes=null){
    const box=document.getElementById('organizeBatchPreview');
    const items=Array.isArray(data?.items)?data.items:[];
    const byId=new Map(items.map(item=>[String(item.log_id),item]));
    const errors=new Map((Array.isArray(data?.errors)?data.errors:[]).map(item=>[String(item.log_id),item.error||'该日志无法预览']));
    const rows=state.rows.map((row,index)=>{
        const id=String(row.id);
        const item=byId.get(id);
        const previewError=item?.error||errors.get(id)||(!item?'服务端未返回此条预览结果':'');
        const source=item?.original_name||row.original_name||row.current_name||row.original_path||'-';
        const target=item&&!previewError?batchPreviewTarget(item):'—';
        const position=item&&!previewError?batchPreviewPosition(item):'—';
        const outcome=outcomes?.get(id);
        const outcomeStatus=outcome?.status||'';
        const failed=outcomeStatus==='failed';
        const success=outcomeStatus==='success';
        const outcomeLabel=outcomes?(failed?'执行失败':success?'已完成':'未返回逐条结果'):'';
        const errorText=outcomes?(failed?(outcome.error||outcome.message||'该条执行失败'):''):previewError;
        const logNumber=failed?`<button type="button" class="jump-btn" data-failed-log="${_attr(id)}" aria-label="打开失败的整理日志 #${_attr(id)}">#${_esc(id)}</button>`:`#${_esc(id)}`;
        return `<article class="organize-batch-preview-row${previewError||failed?' is-error':''}" data-log-id="${_attr(id)}">
            <div class="organize-batch-preview-head"><span class="organize-batch-preview-index">${index+1} / ${state.rows.length} · ${logNumber}</span>${outcomeLabel?`<span class="organize-batch-preview-result ${failed?'is-error':success?'is-success':'is-pending'}">${_esc(outcomeLabel)}</span>`:''}</div>
            <div class="organize-batch-preview-flow"><strong class="organize-batch-preview-source" title="${_attr(source)}">${_esc(source)}</strong><span aria-hidden="true">→</span><code class="organize-batch-preview-target" title="${_attr(target)}">${_esc(target)}</code></div>
            <div class="organize-batch-preview-position">各自季集：${_esc(position)}</div>
            ${errorText?`<div class="organize-batch-preview-error">${_esc(errorText)}</div>`:''}
        </article>`;
    }).join('');
    const failedCount=outcomes?[...outcomes.values()].filter(item=>item.status==='failed').length:0;
    const completeResults=Boolean(outcomes&&state.rows.every(row=>outcomes.has(String(row.id))));
    const intro=outcomes
        ? `<p class="organize-batch-preview-summary ${failedCount?'is-error':completeResults?'is-success':'is-warning'}">${failedCount?`有 ${failedCount} 条失败。点击失败项的日志编号，打开整理日志单独重试。`:completeResults?'整批执行已完成，以下为逐条结果。':'执行请求已返回，但逐条结果不完整；请刷新日志核实，未确认的记录不会标记为成功。'}</p>`
        : `<p class="organize-batch-preview-summary" title="核对每条文件的目标和季集；整批预检通过后才能提交。">预览 · 尚未执行</p>`;
    box.innerHTML=`${intro}<div class="organize-batch-preview-list">${rows}</div>`;
    box.querySelectorAll('[data-failed-log]').forEach(button=>{
        button.addEventListener('click',()=>openOrganizeDetail(Number(button.dataset.failedLog),button));
    });
    box.hidden=false;
}
function batchPreviewCanExecute(data,state){
    if(data?.can_execute!==true||!data.preview_digest||!Array.isArray(data.items)||!Array.isArray(data.errors)||data.errors.length)return false;
    const byId=new Map(data.items.map(item=>[String(item.log_id),item]));
    return state.entries.length===state.rows.length&&state.rows.every(row=>{
        const item=byId.get(String(row.id));
        return Boolean(item&&!item.error&&item.target_path&&item.file_name);
    });
}
async function previewBatchCorrection(candidate){
    const state=batchCorrection;
    if(!state?.active||state.executing||state.executed)return;
    const payload=batchCandidatePayload(candidate);
    if(!payload)return;
    state.previewSerial++;
    const sequence=state.previewSerial;
    state.candidate=payload;
    state.preview=null;
    state.previewDigest='';
    state.executable=false;
    const signature=JSON.stringify({entries:state.entries,candidate:payload});
    const button=document.getElementById('organizeBatchExecuteBtn');
    button.disabled=true;
    const box=document.getElementById('organizeBatchPreview');
    box.hidden=false;
    box.innerHTML='<p class="organize-batch-preview-summary" role="status">正在生成整批无副作用预览…</p>';
    _setOrganizeState('正在逐条预览，尚未写入云盘…');
    try{
        const response=await api('/api/logs/organize/batch/preview',{
            method:'POST',body:JSON.stringify({action:'reorganize',entries:state.entries,candidate:payload}),
        });
        const data=await response.json().catch(()=>({}));
        if(!isBatchCorrectionSession(state.session)||sequence!==state.previewSerial)return;
        if(!response.ok){clearBatchCorrectionPreview(data.error||'批量预览失败','error');return;}
        state.preview=data;
        const resolved=data.items?.find(item=>!item.error&&item.match)?.match;
        if(candidate.explicit_id&&resolved){
            const selected=document.querySelector('#organizeTmdbCandidates .organize-candidate.selected .candidate-info');
            if(selected){
                selected.querySelector('strong').textContent=resolved.title||candidate.title;
                selected.querySelector('span').textContent=`${resolved.year||'—'} · TMDB-${resolved.tmdb_id}`;
            }
        }
        state.previewDigest=String(data.preview_digest||'');
        state.executable=batchPreviewCanExecute(data,state);
        renderBatchCorrectionPreview(data,state);
        button.disabled=!state.executable||state.confirming||state.executing;
        if(state.executable)_setOrganizeState('整批预览完成；尚未写入云盘，请逐行确认后提交','success');
        else _setOrganizeState((data.errors||[]).length?'存在逐条错误，整批不可提交':'服务端未确认整批可执行，请检查预览结果','error');
    }catch(error){
        if(isBatchCorrectionSession(state.session)&&sequence===state.previewSerial)clearBatchCorrectionPreview(error.message||'批量预览失败','error');
    }
}
function batchOutcomeMap(result){
    const outcomes=new Map();
    for(const item of (Array.isArray(result?.completed)?result.completed:[])){
        if(item&&item.log_id!==undefined&&item.log_id!==null)outcomes.set(String(item.log_id),{status:'success',error:''});
    }
    for(const item of (Array.isArray(result?.failed)?result.failed:[])){
        if(item&&item.log_id!==undefined&&item.log_id!==null)outcomes.set(String(item.log_id),{status:'failed',error:item.error||'该条执行失败'});
    }
    return outcomes;
}
async function executeBatchCorrection(){
    const state=batchCorrection;
    if(!state?.active||!state.executable||!state.previewDigest||state.confirming||state.executing||state.executed||state.submitted)return;
    const session=state.session;
    const contextSerial=organizeDetailSerial;
    const entries=state.entries;
    const candidate=state.candidate;
    const previewDigest=state.previewDigest;
    state.confirming=true;
    document.getElementById('organizeBatchExecuteBtn').disabled=true;
    const confirmed=await appConfirm({
        title:'确认批量纠正识别',
        message:`将 ${state.rows.length} 条日志统一纠正为「${state.preview.items.find(item=>item.match)?.match.title||candidate.title||candidate.external_id||candidate.tmdb_id}」。仅执行刚才逐条预览通过的目标；原有各自季集保持不变。`,
        confirmText:'按预览执行',danger:true,
    });
    if(!isBatchCorrectionSession(session))return;
    state.confirming=false;
    if(!confirmed){document.getElementById('organizeBatchExecuteBtn').disabled=false;return;}
    if(!state.executable||state.previewDigest!==previewDigest||state.candidate!==candidate){clearBatchCorrectionPreview('预览已变化，请重新核对后再提交','error');return;}
    state.executing=true;
    const button=document.getElementById('organizeBatchExecuteBtn');
    button.disabled=true;
    button.setAttribute('aria-busy','true');
    _setOrganizeState('批量纠正已提交，正在逐条执行…');
    try{
        const response=await api('/api/logs/organize/batch',{
            method:'POST',body:JSON.stringify({action:'reorganize',entries,candidate,preview_digest:previewDigest}),
        });
        const data=await response.json().catch(()=>({}));
        if(!response.ok){
            if(response.status===409||/过期|expired/i.test(data.error||''))clearBatchCorrectionPreview(data.error||'整批预览已过期，请重新生成','error');
            throw new Error(data.error||'批量纠正执行失败');
        }
        state.submitted=true;
        state.executable=false;
        if(contextSerial===organizeDetailSerial&&isBatchCorrectionSession(session))document.getElementById('organizeBatchCancelBtn').textContent='关闭';
        if(!data.task_id){
            state.executed=true;
            loadOverview();loadOrganize();
            throw new Error('执行接口未返回 task_id，已禁止重复提交；请刷新日志核实执行状态');
        }
        const task=await waitOrganizeTask(data.task_id,null,contextSerial);
        if(!task||!isBatchCorrectionSession(session)||contextSerial!==organizeDetailSerial)return;
        const result=task.result||{};
        state.executed=true;
        const outcomes=batchOutcomeMap(result);
        renderBatchCorrectionPreview(state.preview,state,outcomes);
        const warnings=Array.isArray(result.warnings)?result.warnings:[];
        if(warnings.length){
            const notice=document.createElement('p');
            notice.className='organize-batch-preview-summary is-warning';
            notice.textContent='联动警告：'+warnings.join('；');
            document.getElementById('organizeBatchPreview').prepend(notice);
        }
        const failed=[...outcomes.values()].filter(item=>item.status==='failed').length;
        const complete=state.rows.every(row=>outcomes.has(String(row.id)));
        if(failed)_setOrganizeState(`批量执行完成，但有 ${failed} 条失败；请逐行查看错误`,'error');
        else if(complete)_setOrganizeState(warnings.length?`纠正已完成；${warnings.length} 项联动警告，请查看详情`:`批量执行完成，共 ${state.rows.length} 条；逐条结果已返回`,warnings.length?'warning':'success');
        else _setOrganizeState(`执行请求已返回，但 ${state.rows.length-outcomes.size} 条缺少逐条结果；请刷新日志核实`,'error');
    }catch(error){
        if(isBatchCorrectionSession(session))_setOrganizeState(error.message||'批量纠正执行失败','error');
    }finally{
        if(isBatchCorrectionSession(session)){
            state.executing=false;
            button.removeAttribute('aria-busy');
            button.disabled=true;
        }
    }
}
document.getElementById('organizeBatchRenameBtn').addEventListener('click',()=>runOrganizeBatch('reorganize'));
document.getElementById('organizeBatchRevertBtn').addEventListener('click',()=>runOrganizeBatch('revert'));
document.getElementById('organizeBatchDeleteBtn').addEventListener('click',()=>runOrganizeBatch('delete'));
document.getElementById('organizeBatchSkipBtn').addEventListener('click',runOrganizeBatchSkip);
document.getElementById('organizeBatchExecuteBtn').addEventListener('click',executeBatchCorrection);
document.getElementById('clearOrganizeLogsBtn').addEventListener('click',async(event)=>{
    const button=event.currentTarget;
    if(button.disabled)return;
    // 以确认弹窗展示的筛选为准；异步等待期间不重新读取控件扩大范围。
    const filters=currentOrganizeFilters();
    const filterLabel=[
        document.getElementById('orgOrigin').selectedOptions[0].textContent,
        document.getElementById('orgStatus').selectedOptions[0].textContent,
        filters.q?`关键词：${filters.q}`:'无关键词',
    ].join(' · ');
    button.disabled=true;
    button.setAttribute('aria-busy','true');
    try{
        const confirmed=await appConfirm({
            trigger:button,
            title:'清理当前筛选的整理记录',
            message:`将清理「${filterLabel}」匹配的全部记录（不限当前页），包括对应快照和操作步骤。运行中、待确认及其关联记录会保留；不会删除或移动任何云端、本地媒体文件。`,
            confirmText:'清理匹配记录',danger:true,
            verifyText:'CLEAR',verifyLabel:'输入 CLEAR 确认清理当前筛选记录',
        });
        if(!confirmed){button.disabled=false;button.focus({preventScroll:true});return;}
        const response=await api('/api/logs/organize',{method:'DELETE',body:JSON.stringify({confirm:'CLEAR',...filters})});
        const data=await response.json();
        if(!response.ok)throw new Error(data.error||'清理整理记录失败');
        selectedOrganizeLogs.clear();
        _setOrganizeBatchState(`已清理 ${data.deleted||0} 条记录${data.skipped_busy?`，保留 ${data.skipped_busy} 条运行中/待确认或关联记录`:''}`,'success');
        await Promise.all([loadOverview(),loadOrganize(1)]);
    }catch(error){
        await appAlert({type:'error',title:'清理失败',message:error.message||'清理整理记录失败'});
    }finally{
        button.disabled=false;
        button.setAttribute('aria-busy','false');
    }
});


function _operationToken(){return (crypto.randomUUID?.()||String(Date.now())+'-'+Math.random().toString(16).slice(2)).replaceAll('-','');}
function _setOrganizeState(message,type=''){const el=document.getElementById('organizeOperationState');if(el){el.textContent=message||'';el.className='inline-save-state'+(type?' is-'+type:'');}}
function _formatRole(role){return ({video:'视频',subtitle:'字幕',nfo:'NFO',image:'图片',metadata:'元数据'}[role]||role||'文件');}
function _extractMediaTags(filename){
    if(!filename)return [];
    const tags=[];
    const fn=String(filename);
    const has=pattern=>new RegExp(`(?:^|[^A-Z0-9])(?:${pattern})(?=$|[^A-Z0-9])`,'i').test(fn);
    if(has('2160P|4K|UHD'))tags.push('4K UHD');
    else if(has('1080P|FHD'))tags.push('1080p');
    else if(has('720P'))tags.push('720p');
    if(has('H[._ -]?265|HEVC|X265'))tags.push('HEVC');
    else if(has('H[._ -]?264|AVC|X264'))tags.push('AVC');
    else if(has('AV1'))tags.push('AV1');
    if(has('DV|DOVI|DOLBY[._ -]+VISION'))tags.push('Dolby Vision');
    else if(has('HDR10\\+|HDR10PLUS'))tags.push('HDR10+');
    else if(has('HDR'))tags.push('HDR');
    else if(has('SDR'))tags.push('SDR');
    if(has('WEB[._ -]?DL'))tags.push('WEB-DL');
    else if(has('REMUX'))tags.push('REMUX');
    else if(has('BLU[._ -]?RAY|BDMV'))tags.push('BluRay');
    if(has('ATMOS'))tags.push('Atmos');
    else if(has('TRUEHD'))tags.push('TrueHD');
    else if(has('DTS[._ -]?HD'))tags.push('DTS-HD');
    else if(has('AAC'))tags.push('AAC');
    return tags.slice(0,4);
}
function _formatReleasePosition(position){
    if(!position||typeof position!=='object')return '-';
    const season=position.season!=null?`S${String(position.season).padStart(2,'0')}`:'';
    const episode=position.episode!=null?`E${String(position.episode).padStart(2,'0')}`:'';
    return `${season}${episode}`||'-';
}
function _formatReleaseEvidence(item){
    if(!item||typeof item!=='object')return '-';
    const sourceMap={filename:'文件名',parent:'父目录',parent_directory:'父目录',release_context:'发布信息',recognition_preprocess:'预处理',explicit_marker:'显式标记',title:'标题',year:'年份',regex:'正则'};
    const kindMap={title:'标题',year:'年份',season:'季号',episode:'集号',preprocess_rule:'预处理规则',tmdb_id:'TMDB ID',strip_tail:'剥离尾缀'};
    const source=sourceMap[item?.source]||item?.source||'解析';
    const kind=kindMap[item?.kind]||item?.kind||'证据';
    const value=item?.value==null?'':String(item.value);
    return `${source} · ${kind}${value?`：${value}`:''}`;
}
function _renderReleaseParse(parse){
    const section=document.getElementById('organizeReleaseParseSection');
    const target=document.getElementById('organizeReleaseParse');
    const valid=parse&&typeof parse==='object';
    section.hidden=!valid;
    if(!valid){target.replaceChildren();return;}
    const sourcePosition=_formatReleasePosition(parse.source_position);
    const effectivePosition=_formatReleasePosition(parse.effective_position);
    const isPositionShifted = sourcePosition !== effectivePosition && sourcePosition !== '-' && effectivePosition !== '-';
    const mediaTypeLabel = parse.media_type==='tv'?'剧集':parse.media_type==='movie'?'电影':(parse.media_type||'');
    const evidence=(Array.isArray(parse.evidence)?parse.evidence:[]).slice(0,3);
    const rules=(Array.isArray(parse.preprocess_rules)?parse.preprocess_rules:[]).slice(0,3).map(rule=>({source:'预处理',kind:'规则',value:rule?.name||rule?.action||'规则'}));
    const proof=[...evidence,...rules].slice(0,3);
    target.innerHTML=`
        <div class="organize-parse-card">
            <span class="organize-parse-label">清洗标题</span>
            <div class="organize-parse-main">
                <strong class="organize-parse-title" title="${_attr(parse.title||'')}">${_esc(parse.title||'未提取')}</strong>
                <div class="organize-parse-tags">
                    ${mediaTypeLabel ? `<span class="organize-type-badge"><i data-lucide="${parse.media_type==='tv'?'tv':'film'}"></i>${_esc(mediaTypeLabel)}</span>` : ''}
                    ${parse.year ? `<span class="organize-year-badge">${_esc(parse.year)}</span>` : ''}
                </div>
            </div>
        </div>
        <div class="organize-parse-card">
            <span class="organize-parse-label">季集映射</span>
            <div class="organize-parse-main">
                ${effectivePosition==='-' ? `<span class="organize-parse-empty">${parse.media_type==='movie' ? '电影无季集位置' : '未识别季集'}</span>` : `<code class="organize-pos-badge">${_esc(isPositionShifted ? `${sourcePosition} → ${effectivePosition}` : effectivePosition)}</code>
                <small class="organize-parse-sub">${isPositionShifted ? '已纠偏映射/覆盖' : '未发生位置换算'}</small>`}
            </div>
        </div>
        <div class="organize-parse-card organize-parse-card-proof">
            <span class="organize-parse-label">主要证据</span>
            <div class="organize-proof-chips">
                ${proof.length ? proof.map(item => `<span class="organize-proof-chip" title="${_attr(_formatReleaseEvidence(item))}">${_esc(_formatReleaseEvidence(item))}</span>`).join('') : '<small class="text-muted">历史记录未保存证据快照</small>'}
            </div>
        </div>`;
}
function _renderOrganizeDetail(data){
    invalidateOrganizePreview();
    organizeDetail=data;
    selectedOrganizeCandidate=null;
    document.getElementById('organizeDetailTitle').textContent=`整理日志 #${data.id}`;
    const [statusLabel, statusClass] = orgStatusMap[data.status] || [data.status, 'running'];
    const identityLabel=data.provider==='clean_title'?['清洗入库 · 无完整元数据',data.external_id].filter(Boolean).join(' · '):data.provider==='metatube'&&data.external_id?`MetaTube · ${data.external_id}`:(data.tmdb_id?`TMDB-${data.tmdb_id}`:'');
    const subtitleParts = [
        data.confirmation_actor==='agent' ? 'Agent 确认' : '',
        data.title,
        data.year,
        identityLabel,
    ].filter(Boolean);
    const subtitle=document.getElementById('organizeDetailSubtitle');
    subtitle.removeAttribute('title');
    subtitle.innerHTML = `
        <span class="organize-detail-status-badge ${statusClass}">
            <span class="status-dot"></span>
            <span>${_esc(statusLabel)}</span>
        </span>
        <span class="organize-detail-media-meta">${_esc(subtitleParts.join(' · ') || '媒体组纠偏与操作审计')}</span>
    `;
    const notice=document.getElementById('organizeSafetyNotice');
    const related=data.related_logs||[];
    notice.hidden=!data.safety_notice&&!related.length;
    notice.classList.toggle('is-related',!data.safety_notice);
    notice.textContent=data.safety_notice||'';
    if(related.length){
        notice.append(document.createTextNode(' 同一文件的其它整理记录（按最近更新排序）：'));
        for(const record of related){
            const button=document.createElement('button');
            button.type='button';button.className='jump-btn';
            button.textContent=`#${record.id} · ${orgStatusMap[record.status]?.[0]||record.status}`;
            button.title=record.updated_at||'';
            button.addEventListener('click',()=>openOrganizeDetail(record.id,button));
            notice.append(button);
        }
    }
    const originalName = data.original_name || '-';
    const currentName = data.current_name || '-';
    const originalParentId = data.original_parent_id || '-';
    const currentParentId = data.current_parent_id || '-';
    document.getElementById('organizeDetailSummary').innerHTML = `
        <div class="organize-flow-hero">
            <div class="organize-flow-node from-node">
                <div class="organize-flow-node-badge">
                    <i data-lucide="folder-input"></i>
                    <span>原始来源</span>
                </div>
                <div class="organize-flow-filename" title="${_attr(originalName)}">
                    <strong>${_esc(originalName)}</strong>
                </div>
                <div class="organize-flow-meta">
                    <span class="organize-meta-chip" title="原始目录 ID: ${_attr(originalParentId)}">
                        <i data-lucide="database"></i>
                        <span>目录 ID: ${_esc(originalParentId)}</span>
                    </span>
                </div>
            </div>
            <div class="organize-flow-arrow">
                <div class="organize-flow-status-pill ${statusClass}">
                    <span class="status-dot"></span>
                    <span>${_esc(statusLabel)}</span>
                </div>
                <div class="organize-flow-connector"><i data-lucide="arrow-right"></i></div>
            </div>
            <div class="organize-flow-node to-node">
                <div class="organize-flow-node-badge is-target">
                    <i data-lucide="film"></i>
                    <span>归档目标</span>
                </div>
                <div class="organize-flow-filename is-target" title="${_attr(currentName)}">
                    <strong>${_esc(currentName)}</strong>
                </div>
                <div class="organize-flow-meta">
                    <span class="organize-meta-chip" title="当前目录 ID: ${_attr(currentParentId)}">
                        <i data-lucide="database"></i>
                        <span>目录 ID: ${_esc(currentParentId)}</span>
                    </span>
                </div>
            </div>
        </div>
        ${data.error ? `
            <div class="organize-summary-alert ${data.status==='skipped'?'is-skipped':'is-error'}">
                <i data-lucide="${data.status==='skipped'?'info':'alert-triangle'}"></i>
                <div>
                    <strong>${data.status==='skipped'?'跳过说明':'错误诊断'}</strong>
                    <p>${_esc(data.error)}</p>
                </div>
            </div>
        ` : ''}
    `;
    _renderReleaseParse(data.release_parse);
    const items=data.items||[];
    document.getElementById('organizeDetailFilesSection').hidden=false;
    document.getElementById('organizeDetailItems').innerHTML=items.length?items.map(item=>{
        const fn = item.current_name || item.original_name || item.file_id;
        const tags = _extractMediaTags(fn);
        const rawRole = String(item.role || 'video');
        const role = ['video','subtitle','nfo','image','metadata'].includes(rawRole) ? rawRole : 'metadata';
        const roleIcon = role==='video' ? 'video' : role==='subtitle' ? 'captions' : 'file-text';
        const roleLabel = _formatRole(rawRole);
        const st = item.status || '-';
        const [stLabel, stClass] = orgStatusMap[st] || [st, 'paused'];
        return `
            <div class="organize-item organize-item-card">
                <div class="organize-item-role-col">
                    <span class="organize-item-role role-${role}">
                        <i data-lucide="${roleIcon}"></i>
                        <span>${_esc(roleLabel)}</span>
                    </span>
                </div>
                <div class="organize-item-content">
                    <div class="organize-item-name-row">
                        <strong class="organize-item-name" title="${_attr(fn)}">${_esc(fn)}</strong>
                        ${tags.length ? `<div class="organize-item-tags">${tags.map(t=>`<span class="organize-spec-tag">${_esc(t)}</span>`).join('')}</div>` : ''}
                    </div>
                    <div class="organize-item-meta">
                        <span>ID: ${_esc(item.file_id || '-')}</span>
                        <span>·</span>
                        <span>父目录: ${_esc(item.current_parent_id || '-')}</span>
                    </div>
                    ${item.error ? `<div class="organize-item-reason"><i data-lucide="alert-circle"></i><span>${item.status==='skipped'?'跳过原因':'错误'}：${_esc(item.error)}</span></div>` : ''}
                </div>
                <div class="organize-item-status-col">
                    <span class="status-pill ${stClass}">${_esc(stLabel)}</span>
                </div>
            </div>
        `;
    }).join(''):'<div class="table-empty">旧记录没有媒体组成员快照</div>';
    const operations=data.operations||[];document.getElementById('organizeOperationSection').hidden=!operations.length;document.getElementById('organizeDetailOperations').innerHTML=operations.map(step=>`<div class="organize-operation"><span class="status-pill ${step.status==='success'?'done':step.status==='failed'?'failed':'running'}">${_esc(step.status)}</span><div><strong>${_esc(step.action)}</strong><small>${_esc(step.from_name||'-')} → ${_esc(step.to_name||'-')}</small>${step.error?`<small class="organize-item-reason">错误：${_esc(step.error)}</small>`:''}</div><time>${_esc(step.finished_at||step.started_at||'-')}</time></div>`).join('');
    const audits=data.delete_audits||[];document.getElementById('organizeDeleteAuditSection').hidden=!audits.length;document.getElementById('organizeDeleteAudits').innerHTML=audits.map(audit=>`<div class="organize-delete-audit"><span class="status-pill ${audit.status==='success'?'done':audit.status==='failed'?'failed':'paused'}">${_esc(audit.status)}</span><div><strong>${_esc(audit.reason||'未记录原因')}</strong><small>${_esc(audit.file_name||audit.file_id)}${audit.replacement_name?` → 替换为 ${_esc(audit.replacement_name)}`:''}</small><small>${_esc(audit.provider||'guangya')} · ${_esc(audit.provider_result||audit.error||'-')}</small></div></div>`).join('');
    document.getElementById('organizeTmdbQuery').value=data.title||data.original_name||'';
    document.getElementById('organizeTmdbYear').value=data.year||'';
    document.getElementById('organizeTmdbType').value=onOrganizeDetailClose?profiledBatchMediaType(data):data.media_type==='tv'?'tv':'movie';
    // 只有用户填写的位置才是本次人工覆盖，历史记录由预览重新核对。
    document.getElementById('organizeSeasonOverride').value='';
    document.getElementById('organizeEpisodeOverride').value='';
    syncOrganizeRecognitionFields();
    syncOrganizePositionFields();
    document.getElementById('organizeCorrectionPanel').hidden=!data.allowed_actions.search;
    document.getElementById('organizeReorganizeBtn').disabled=true;
    document.getElementById('organizeReturnBtn').disabled=!data.allowed_actions.return_to_source;
    document.getElementById('organizeRevertBtn').disabled=!data.allowed_actions.revert;
    const skipButton=document.getElementById('organizeSkipBtn');
    skipButton.hidden=skipButton.disabled=!data.allowed_actions.skip;
    const deleteButton=document.getElementById('organizeDeleteBtn');
    deleteButton.disabled=!data.allowed_actions.delete;
    deleteButton.hidden=!data.allowed_actions.delete;
    setOrganizeDetailActionsVisible(true);
    document.getElementById('organizeTmdbCandidates').replaceChildren();_setOrganizeState('');
    window.renderLucideIcons?.(document.getElementById('organizeDetailModal'));
}
function setOrganizeDetailActionsVisible(visible){
    const actions=document.querySelector('.organize-single-actions');
    actions.inert=!visible;
    actions.style.visibility=visible?'':'hidden';
}
function clearOrganizeDetailDisplay(logId,body){
    document.getElementById('organizeDetailTitle').textContent=`整理日志 #${logId}`;
    const subtitle=document.getElementById('organizeDetailSubtitle');
    subtitle.replaceChildren();
    subtitle.removeAttribute('title');
    for(const id of ['organizeDetailSummary','organizeSafetyNotice','organizeDetailItems','organizeDetailOperations','organizeDeleteAudits']){
        document.getElementById(id).replaceChildren();
    }
    for(const id of ['organizeSafetyNotice','organizeDetailFilesSection','organizeOperationSection','organizeDeleteAuditSection']){
        document.getElementById(id).hidden=true;
    }
    _renderReleaseParse(null);
    body.scrollTop=0;
}
async function readOrganizeDetail(logId,confirmationId=''){
    const query=confirmationId?`?confirmation_id=${encodeURIComponent(confirmationId)}`:'';
    const response=await api(`/api/logs/organize/${logId}${query}`);
    const data=await response.json().catch(()=>({}));
    if(!response.ok||data?.id!==logId)throw new Error(`日志 #${logId}：${data?.error||'详情加载失败'}`);
    return {...data,confirmation_id:confirmationId};
}

async function openOrganizeDetail(logId,trigger,detail=null){
    const modal=document.getElementById('organizeDetailModal');
    const body=modal.querySelector('.organize-detail-body');
    const previous=organizeDetail;
    const confirmationId=detail?.confirmation_id||(!trigger&&previous?.id===logId?previous.confirmation_id:'')||'';
    const sameDetail=!modal.hidden&&!batchCorrection&&previous?.id===logId&&
        (previous.confirmation_id||'')===confirmationId;
    invalidateBatchCorrection();
    const serial=organizeDetailSerial;
    organizeDetail=null;
    document.getElementById('organizeCorrectionPanel').hidden=true;
    setOrganizeDetailActionsVisible(false);
    if(!sameDetail)clearOrganizeDetailDisplay(logId,body);
    if(modal.hidden)organizeModal.open(trigger);
    else if(trigger&&!trigger.isConnected)modal.querySelector('[data-modal-close]').focus({preventScroll:true});
    _setOrganizeState('正在读取媒体组快照...');
    try{
        const data=detail||await readOrganizeDetail(logId,confirmationId);
        if(serial===organizeDetailSerial)_renderOrganizeDetail(data);
    }catch(error){if(serial===organizeDetailSerial)_setOrganizeState(error.message,'error');}
}
function organizeRecognitionProfile(){return organizeDetail?.recognition||{provider:'tmdb',label:'TMDB',nsfw_only:false,query_placeholder:'输入片名或剧名'};}
function acceptsOrganizeTmdbId(){return !organizeRecognitionProfile().nsfw_only&&Boolean(batchCorrection?.active||onOrganizeDetailClose);}
function syncOrganizeRecognitionFields(){
    const profile=organizeRecognitionProfile();
    const nsfwOnly=Boolean(profile.nsfw_only);
    document.getElementById('organizeRecognitionTitle').textContent=nsfwOnly?'重新识别 · MetaTube':'重新识别';
    document.getElementById('organizeTmdbQuery').placeholder=acceptsOrganizeTmdbId()?'输入作品名或 TMDB ID':
        profile.query_placeholder||(nsfwOnly?'输入番号或包含番号的文件名':'输入片名或剧名');
    document.querySelectorAll('[data-recognition-tmdb-only]').forEach(element=>{element.hidden=nsfwOnly;});
    document.getElementById('organizeRecognitionSearchLabel').textContent=nsfwOnly?'识别番号':'搜索';
    if(nsfwOnly)document.getElementById('organizeTmdbType').value='movie';
}
async function searchOrganizeTmdb(){
    if(!organizeDetail)return;
    const {id,confirmation_id}=organizeDetail;
    const profile=organizeRecognitionProfile();
    const query=document.getElementById('organizeTmdbQuery').value.trim();
    const year=profile.nsfw_only?'':document.getElementById('organizeTmdbYear').value.trim();
    const media_type=profile.nsfw_only?'movie':document.getElementById('organizeTmdbType').value;
    const batch=batchCorrection;
    const serial=organizeDetailSerial;
    const sequence=batch?++batch.searchSerial:++organizeSearchSerial;
    const current=()=>batch?isBatchCorrectionSession(batch.session)&&sequence===batch.searchSerial:
        serial===organizeDetailSerial&&sequence===organizeSearchSerial;
    const candidates=document.getElementById('organizeTmdbCandidates');
    resetOrganizeCandidates();
    if(batch){
        clearBatchCorrectionPreview();
        if(!query){_setOrganizeState('请输入作品名或 TMDB ID','error');return;}
    }else invalidateOrganizePreview();
    if(acceptsOrganizeTmdbId()&&/^\d+$/.test(query)){
        const candidate={tmdb_id:query,external_id:query,provider:'tmdb',media_type,title:`TMDB-${query}`,explicit_id:true};
        renderOrganizeCandidates([candidate]);
        await selectOrganizeCandidate(candidate,candidates.firstElementChild);
        return;
    }
    _setOrganizeState(`正在搜索 ${profile.label||'媒体信息'}...`);
    try{
        const response=await api(`/api/logs/organize/${id}/recognition/search`,{method:'POST',
            body:JSON.stringify({query,year,media_type,...(confirmation_id?{confirmation_id}:{})})});
        const data=await response.json().catch(()=>({}));
        if(!current())return;
        if(!response.ok)throw new Error(data.error||'搜索失败');
        renderOrganizeCandidates(data.candidates||[]);
        const message=batch?'请选择一个候选并预览整批':'请选择候选并预览命名';
        _setOrganizeState(data.candidates?.length?message:'没有找到精确候选',data.candidates?.length?'success':'error');
    }catch(error){
        if(current())_setOrganizeState(error.message||'搜索失败','error');
    }
}
function renderOrganizeCandidates(candidates){const box=document.getElementById('organizeTmdbCandidates');box.replaceChildren();candidates.forEach(candidate=>{const row=document.createElement('button');row.type='button';row.className='candidate-item organize-candidate';const provider=String(candidate.provider||'tmdb').toLowerCase();const identity=provider==='metatube'?`MetaTube · ${candidate.external_id||'-'}`:(provider==='clean_title'?`清洗标题 · ${candidate.external_id||'-'}`:`TMDB-${candidate.tmdb_id||candidate.external_id||'-'}`);const action=candidate.explicit_id?'指定 ID':provider==='clean_title'?'清洗标题后入库':`${Math.round((candidate.score||0)*100)}%`;row.innerHTML=`<div class="candidate-info"><strong>${_esc(candidate.title||candidate.external_id||candidate.tmdb_id)}</strong><span class="text-muted">${_esc(candidate.year||'-')} · ${_esc(identity)}</span></div><span class="tag-mini">${_esc(action)}</span>`;row.addEventListener('click',()=>selectOrganizeCandidate(candidate,row));box.appendChild(row);});}
function syncOrganizePositionFields(){const isTv=!organizeRecognitionProfile().nsfw_only&&document.getElementById('organizeTmdbType').value==='tv';document.getElementById('organizePositionFields').hidden=!isTv;}
function organizeCandidatePayload(candidate=selectedOrganizeCandidate){
    if(!candidate)return null;
    if(batchCorrection?.active)return batchCandidatePayload(candidate);
    const payload={...candidate};
    if(organizeDetail?.confirmation_id)payload.confirmation_id=organizeDetail.confirmation_id;
    payload.provider=String(payload.provider||'tmdb').toLowerCase();
    payload.external_id=String(payload.external_id||payload.tmdb_id||'');
    payload.tmdb_id=String(payload.tmdb_id||'');
    if(payload.media_type==='tv'){
        const season=document.getElementById('organizeSeasonOverride').value.trim();
        const episode=document.getElementById('organizeEpisodeOverride').value.trim();
        if(season!=='')payload.season=Number(season);
        if(episode!=='')payload.episode=Number(episode);
    }
    return payload;
}
let organizePreviewSequence=0;
async function previewOrganizeCandidate(candidate){
    if(batchCorrection?.active){
        await previewBatchCorrection(candidate);
        return;
    }
    const payload=organizeCandidatePayload(candidate);
    if(!payload)return;
    if(candidate!==selectedOrganizeCandidate){
        invalidateOrganizePreview();
        return;
    }
    invalidateOrganizePreview();
    const sequence=organizePreviewSequence;
    _setOrganizeState('正在生成无副作用预览...');
    try{
        const response=await api(`/api/logs/organize/${organizeDetail.id}/reorganize/preview`,{
            method:'POST',body:JSON.stringify(payload),
        });
        const data=await response.json();
        if(sequence!==organizePreviewSequence)return;
        if(!response.ok)throw new Error(data.error||'预览失败');
        if(!data.preview_digest||data.version!==organizeDetail.version){
            throw new Error('整理预览与当前详情不一致，请刷新详情后重新预览');
        }
        organizePreview={payload,digest:data.preview_digest};
        const box=document.getElementById('organizeNamingPreview');
        const fullTarget=[data.target_path,data.file_name].filter(Boolean).join('/');
        box.hidden=false;
        box.innerHTML=`<div><span class="text-muted">影片目录</span><code>${_esc(data.media_dir||data.target_path||'-')}</code></div><div><span class="text-muted">视频文件</span><code>${_esc(data.file_name||'-')}</code></div><div class="organize-preview-full"><span class="text-muted">完整目标</span><code>${_esc(fullTarget||'-')}</code></div><div class="organize-preview-rule"><span class="text-muted">规则来源</span><code>命名规则来自「整理规则 → 识别与命名」</code></div>${(data.items||[]).filter(item=>item.role!=='video').map(item=>`<div><span class="text-muted">${_esc(_formatRole(item.role))}</span><code>${_esc(item.to_name)}</code></div>`).join('')}`;
        const canExecute=canExecuteOrganizePreview();
        document.getElementById('organizeReorganizeBtn').disabled=!canExecute;
        _setOrganizeState(canExecute?'预览完成，尚未写入云盘':'预览完成，但当前日志不允许执行重新整理',canExecute?'success':'error');
    }catch(error){
        if(sequence===organizePreviewSequence){
            invalidateOrganizePreview(error.message,'error');
        }
    }
}

async function selectOrganizeCandidate(candidate,row){
    if(!row?.isConnected||!organizeDetail)return;
    clearTimeout(organizePositionPreviewTimer);
    selectedOrganizeCandidate=candidate;
    document.querySelectorAll('.organize-candidate').forEach(item=>item.classList.toggle('selected',item===row));
    if(batchCorrection?.active){
        if(!organizeRecognitionProfile().nsfw_only){
            document.getElementById('organizeTmdbType').value=candidate.media_type==='tv'?'tv':'movie';
            syncOrganizePositionFields();
        }
    }
    await previewOrganizeCandidate(candidate);
}
function organizeTaskFailure(task,batch=false){
    const result=task.result||{};
    const failed=Array.isArray(result.failed)?result.failed:[];
    if(batch&&failed.length&&['completed','partial','failed'].includes(task.status))return '';
    if(task.status==='completed'&&result.success!==false&&!result.error&&!failed.length)return '';
    const fallback={stopped:'后台操作已停止',cancelled:'后台操作已取消',manual_review:'后台操作需要人工复核'};
    return task.error||result.error||failed[0]?.error||task.message||fallback[task.status]||'后台操作未完整完成，请核对日志';
}
async function waitOrganizeTask(taskId,logId,contextSerial=null,deleting=false){
    if(!taskId)throw new Error('操作接口未返回 task_id');
    const batch=!logId;
    const terminalStatuses=new Set(['completed','partial','failed','stopped','cancelled','manual_review']);
    const isCurrent=()=>contextSerial===null||contextSerial===organizeDetailSerial;
    try{
        for(let attempt=0;attempt<180;attempt++){
            await new Promise(resolve=>setTimeout(resolve,1000));
            const response=await api(`/api/guangya/organize/status?task_id=${encodeURIComponent(taskId)}`);
            const task=await response.json().catch(()=>({}));
            if(!response.ok)throw new Error(task.error||'任务状态读取失败');
            if(String(task.id)!==String(taskId))throw new Error('任务状态返回的 task_id 不匹配');
            if(contextSerial!==null&&!isCurrent())return null;
            const status=String(task.status||'').toLowerCase();
            if(terminalStatuses.has(status)){
                loadOverview();loadOrganize(organizePage,Boolean(onOrganizeDetailClose));
                const failure=organizeTaskFailure(task,batch);
                if(failure&&!(batch&&deleting))throw new Error(failure);
                if(batch)return task;
                if(logId&&isCurrent()){
                    const reopenRequest=openOrganizeDetail(logId);
                    const reopenedSerial=organizeDetailSerial;
                    await reopenRequest;
                    if(reopenedSerial===organizeDetailSerial){
                        const warnings=Array.isArray(task.result?.warnings)?task.result.warnings:[];
                        const countsKnown=Number.isInteger(task.result?.deleted)&&task.result.deleted>=0&&Number.isInteger(task.result?.empty_dirs_cleaned)&&task.result.empty_dirs_cleaned>=0;
                        const message=deleting?(countsKnown?`回收 ${task.result.deleted} 个文件、${task.result.empty_dirs_cleaned} 个空目录`:'回收数量未返回，请核对日志'):'云端操作已完成';
                        _setOrganizeState(`${message}${warnings.length?`；${warnings.join('；')}`:''}`,deleting&&(warnings.length||!countsKnown)?'error':'success');
                    }
                }
                return task;
            }
            if((logId||contextSerial!==null)&&isCurrent())_setOrganizeState(task.message||'后台操作执行中...');
        }
        throw new Error('后台操作仍在执行，请稍后重新打开详情查看');
    }catch(error){
        if(contextSerial!==null&&!isCurrent())return null;
        throw error;
    }
}
async function runOrganizeAction(path,method='POST',extra={}){
    if(!organizeDetail)return;
    const logId=organizeDetail.id;
    const contextSerial=organizeDetailSerial;
    _setOrganizeState('操作已提交，正在后台执行...');
    try{
        const response=await api(`/api/logs/organize/${logId}${path}`,{method,body:JSON.stringify({operation_token:_operationToken(),expected_version:organizeDetail.version,...extra})});
        const data=await response.json();
        if(contextSerial!==organizeDetailSerial)return;
        if(!response.ok)throw new Error(data.error||'操作提交失败');
        _setOrganizeState(data.message||'操作已启动');
        await waitOrganizeTask(data.task_id,logId,contextSerial,method==='DELETE');
    }catch(error){
        if(contextSerial===organizeDetailSerial)_setOrganizeState(error.message,'error');
    }
}
function canExecuteOrganizePreview(preview=organizePreview){
    return Boolean(organizeDetail?.allowed_actions?.reorganize&&preview&&preview===organizePreview);
}
async function runOrganizeReorganize(){
    if(batchCorrection?.active){
        await executeBatchCorrection();
        return;
    }
    const serial=organizeDetailSerial;
    const preview=organizePreview;
    if(!selectedOrganizeCandidate||!preview){
        _setOrganizeState('请先选择候选并等待预览成功','error');
        return;
    }
    if(!canExecuteOrganizePreview(preview)){
        invalidateOrganizePreview('当前日志不允许执行重新整理，请刷新后核对状态','error');
        return;
    }
    const payload=preview.payload;
    const currentPayload=organizeCandidatePayload(selectedOrganizeCandidate);
    if(JSON.stringify(currentPayload)!==JSON.stringify(payload)){
        invalidateOrganizePreview('参数或候选已变化，请重新预览后再执行','error');
        return;
    }
    document.getElementById('organizeReorganizeBtn').disabled=true;
    const position=payload.media_type==='tv'?[payload.season!==undefined?`S${String(payload.season).padStart(2,'0')}`:'',payload.episode!==undefined?`E${String(payload.episode).padStart(2,'0')}`:''].filter(Boolean).join(''):'';
    const confirmed=await appConfirm({
        title:'重新整理媒体组',
        message:`按 ${payload.title||payload.external_id||payload.tmdb_id}${position?` · ${position}`:''} 重新整理整个媒体组。`,
        confirmText:'执行重新整理',danger:true,
    });
    if(!confirmed||organizePreview!==preview||serial!==organizeDetailSerial){
        if(serial===organizeDetailSerial)document.getElementById('organizeReorganizeBtn').disabled=!canExecuteOrganizePreview();
        return;
    }
    if(!canExecuteOrganizePreview(preview)){
        invalidateOrganizePreview('当前日志状态已变化，不能执行重新整理','error');
        return;
    }
    invalidateOrganizePreview();
    try{
        await runOrganizeAction('/reorganize','POST',{...payload,preview_digest:preview.digest});
    }finally{
        if(serial===organizeDetailSerial)document.getElementById('organizeReorganizeBtn').disabled=!canExecuteOrganizePreview();
    }
}

async function returnOrganizeToSource(){const serial=organizeDetailSerial;const confirmed=await appConfirm({title:'送回源目录',message:'将视频和全部伴随文件送回各自保存的原始父目录，并恢复原文件名。',confirmText:'送回源目录',danger:true});if(confirmed&&serial===organizeDetailSerial)await runOrganizeAction('/return-to-source');}
async function revertOrganize(){const serial=organizeDetailSerial;const confirmed=await appConfirm({title:'回退最近操作',message:'按最近一次成功操作的持久化步骤回退，不会从路径猜测文件名。',confirmText:'执行回退',danger:true});if(confirmed&&serial===organizeDetailSerial)await runOrganizeAction('/revert');}
async function deleteOrganizeGroup(){const serial=organizeDetailSerial;const confirmed=await appConfirm({title:'移入光鸭回收站',message:'会回收该日志明确记录的整个媒体组及移空的直接父目录；属于已完成下载任务的，还会清理已确认归属的空暂存目录，直到该任务的 MF 目录。其他文件、非空目录、公共下载目录、来源根和归档根会保留。可在光鸭回收站恢复。',confirmText:'移入回收站',danger:true,verifyText:'DELETE',verifyLabel:'输入 DELETE 确认移入回收站'});if(confirmed&&serial===organizeDetailSerial)await runOrganizeAction('','DELETE',{confirm:'DELETE'});}
document.getElementById('organizeTmdbSearchBtn').addEventListener('click',searchOrganizeTmdb);
document.getElementById('organizeTmdbQuery').addEventListener('keydown',event=>{if(event.key==='Enter')searchOrganizeTmdb();});
document.getElementById('organizeTmdbQuery').addEventListener('input',invalidateOrganizeSearchInputs);
document.getElementById('organizeTmdbYear').addEventListener('input',invalidateOrganizeSearchInputs);
document.getElementById('organizeTmdbType').addEventListener('change',()=>{syncOrganizePositionFields();invalidateOrganizeSearchInputs();});
for(const id of ['organizeSeasonOverride','organizeEpisodeOverride'])document.getElementById(id).addEventListener('input',()=>{
    clearTimeout(organizePositionPreviewTimer);
    const candidate=selectedOrganizeCandidate;
    if(!candidate)return;
    if(batchCorrection?.active)clearBatchCorrectionPreview('季号已更改，正在重新生成整批预览…');
    else invalidateOrganizePreview('季集已更改，正在重新生成预览…');
    organizePositionPreviewTimer=setTimeout(()=>{
        if(candidate===selectedOrganizeCandidate)previewOrganizeCandidate(candidate);
    },300);
});
document.getElementById('organizeReorganizeBtn').addEventListener('click',runOrganizeReorganize);
document.getElementById('organizeReturnBtn').addEventListener('click',returnOrganizeToSource);
document.getElementById('organizeRevertBtn').addEventListener('click',revertOrganize);
document.getElementById('organizeDeleteBtn').addEventListener('click',deleteOrganizeGroup);
async function skipOrganizeGroup(){
    const serial=organizeDetailSerial,logId=organizeDetail?.id,button=document.getElementById('organizeSkipBtn');
    if(!logId||button.disabled||!organizeDetail.allowed_actions?.skip)return;
    button.disabled=true;
    try{
        const confirmed=await appConfirm({title:'跳过待确认',message:'结束这条日志所属的待确认组：文件保持原位，日志标记为“跳过”。同组的其他日志会一并结束；以后重新执行整理时仍会再次识别。',confirmText:'跳过此组',trigger:button});
        if(!confirmed||serial!==organizeDetailSerial)return;
        const {failed,message}=await skipOrganizeLogs([logId]);
        loadOverview();loadOrganize(organizePage);
        if(serial!==organizeDetailSerial)return;
        const reopen=openOrganizeDetail(logId),reopened=organizeDetailSerial;
        await reopen;
        if(reopened===organizeDetailSerial)_setOrganizeState(message,failed.length?'error':'success');
    }catch(error){if(serial===organizeDetailSerial)_setOrganizeState(error.message||'跳过失败，请刷新后重试','error');}
    finally{if(serial===organizeDetailSerial)button.disabled=!organizeDetail?.allowed_actions?.skip;}
}
document.getElementById('organizeSkipBtn').addEventListener('click',skipOrganizeGroup);

function renderRuntimeLogs(){
    const filter=document.getElementById('runtimeFilter').value.trim().toLowerCase();
    const level=document.getElementById('runtimeLevel').value;
    let visible=runtimeLines;
    if(level) visible=visible.filter(line=>line.includes(' | ' + level.padEnd(7, ' ') + ' |'));
    if(filter) visible=visible.filter(line=>line.toLowerCase().includes(filter));
    const view=document.getElementById('runtimeLogView');view.textContent=(runtimeHistoryNotice?[runtimeHistoryNotice,...visible]:visible).join('\n');
    if(document.getElementById('runtimeAutoScroll').checked)view.scrollTop=view.scrollHeight;
}
function appendRuntimeLine(line){
    runtimeLines.push(String(line||''));
    if(runtimeLines.length>3000)runtimeLines.splice(0,runtimeLines.length-3000);
    if(!runtimePaused)renderRuntimeLogs();
}
function connectRuntimeStream(requestSerial=runtimeRequestSerial){
    if(requestSerial!==runtimeRequestSerial||activeTab!=='runtime'||runtimeSource)return;
    const state=document.getElementById('runtimeState');
    const params=new URLSearchParams({offset:String(runtimeOffset),stream_id:runtimeStreamId,checkpoint:runtimeCheckpoint,generation:String(runtimeGeneration)});
    const source=new EventSource('/api/logs/runtime/stream?'+params.toString());
    runtimeSource=source;
    const isCurrent=()=>requestSerial===runtimeRequestSerial&&activeTab==='runtime'&&runtimeSource===source;
    const applyCursor=payload=>{runtimeOffset=payload.offset??runtimeOffset;runtimeStreamId=payload.stream_id??runtimeStreamId;runtimeCheckpoint=payload.checkpoint??runtimeCheckpoint;runtimeGeneration=payload.generation??runtimeGeneration;};
    source.addEventListener('open',()=>{if(!isCurrent())return;state.textContent='实时连接正常';state.className='runtime-log-state is-online';});
    source.addEventListener('log',event=>{if(!isCurrent())return;const payload=JSON.parse(event.data);applyCursor(payload);appendRuntimeLine(payload.line);});
    source.addEventListener('cursor',event=>{if(!isCurrent())return;applyCursor(JSON.parse(event.data||'{}'));});
    source.addEventListener('reset',event=>{if(!isCurrent())return;const payload=JSON.parse(event.data||'{}');applyCursor(payload);if(payload.reason==='cleared'){runtimeLines=[];runtimeHistoryNotice='';renderRuntimeLogs();return;}appendRuntimeLine(payload.notice||(payload.reason==='tail_rebase'?'--- 日志更新较快，已跳至最新片段 ---':'--- 日志文件已轮转，继续读取新文件 ---'));});
    source.onerror=()=>{
        if(!isCurrent()){source.close();return;}
        state.textContent='连接中断，正在从最新位置重连';state.className='runtime-log-state is-error';
        source.close();runtimeSource=null;
        window.clearTimeout(runtimeReconnectTimer);
        runtimeReconnectTimer=setTimeout(()=>connectRuntimeStream(requestSerial),1500);
    };
}
async function startRuntimeLogs(){
    if(runtimeSource&&activeTab==='runtime')return;
    const requestSerial=++runtimeRequestSerial;
    window.clearTimeout(runtimeReconnectTimer);runtimeReconnectTimer=null;
    const state=document.getElementById('runtimeState');state.textContent='正在加载历史日志...';state.className='runtime-log-state is-connecting';
    try{
        const response=await fetch('/api/logs/runtime?lines=300');
        const data=await response.json().catch(()=>({}));
        if(!response.ok)throw new Error(data.error||'日志加载失败');
        if(requestSerial!==runtimeRequestSerial||activeTab!=='runtime')return;
        runtimeLines=data.lines||[];runtimeHistoryNotice=data.notice||'';
        runtimeOffset=data.offset||0;runtimeStreamId=data.stream_id||'';runtimeCheckpoint=data.checkpoint||'';runtimeGeneration=data.generation||0;renderRuntimeLogs();connectRuntimeStream(requestSerial);
    }catch(error){
        if(requestSerial!==runtimeRequestSerial||activeTab!=='runtime')return;
        state.textContent=`${error.message}，正在重试`;state.className='runtime-log-state is-error';
        window.clearTimeout(runtimeReconnectTimer);
        runtimeReconnectTimer=setTimeout(()=>{
            if(requestSerial===runtimeRequestSerial&&activeTab==='runtime')startRuntimeLogs();
        },1500);
    }
}
function stopRuntimeLogs(){
    ++runtimeRequestSerial;
    window.clearTimeout(runtimeReconnectTimer);runtimeReconnectTimer=null;
    if(runtimeSource){runtimeSource.close();runtimeSource=null;}
    const state=document.getElementById('runtimeState');state.textContent='未连接';state.className='runtime-log-state';
}
document.getElementById('runtimeFilter').addEventListener('input',renderRuntimeLogs);
document.getElementById('runtimeLevel').addEventListener('change',renderRuntimeLogs);
document.getElementById('runtimePauseBtn').addEventListener('click',event=>{runtimePaused=!runtimePaused;event.currentTarget.innerHTML=`<i data-lucide="${runtimePaused?'play':'pause'}"></i>${runtimePaused?'继续':'暂停'}`;if(!runtimePaused)renderRuntimeLogs();});
async function clearRuntimeLogs(){
    if(runtimeClearPending)return;
    runtimeClearPending=true;
    const button=document.getElementById('runtimeClearBtn');const state=document.getElementById('runtimeState');button.disabled=true;
    const requestSerial=++runtimeRequestSerial;
    window.clearTimeout(runtimeReconnectTimer);runtimeReconnectTimer=null;
    if(runtimeSource){runtimeSource.close();runtimeSource=null;}
    state.textContent='正在清空持久化日志...';state.className='runtime-log-state is-connecting';
    try{
        const response=await api('/api/logs/runtime',{method:'DELETE'});const data=await response.json().catch(()=>({}));
        if(!response.ok)throw new Error(data.error||'清空日志失败');
        if(requestSerial!==runtimeRequestSerial||activeTab!=='runtime')return;
        runtimeLines=[];runtimeHistoryNotice='';runtimeOffset=data.offset||0;runtimeStreamId=data.stream_id||'';runtimeCheckpoint=data.checkpoint||'';runtimeGeneration=data.generation||0;renderRuntimeLogs();
        state.textContent='日志已清空，实时连接正常';state.className='runtime-log-state is-online';connectRuntimeStream(requestSerial);
    }catch(error){
        if(requestSerial!==runtimeRequestSerial||activeTab!=='runtime')return;
        state.textContent=`清空失败：${error.message||'未知错误'}`;state.className='runtime-log-state is-error';
        connectRuntimeStream(requestSerial);
        await appAlert({type:'error',title:'清空日志失败',message:error.message||'持久化日志未被清空，请稍后重试。'});
    }finally{runtimeClearPending=false;button.disabled=false;}
}
document.getElementById('runtimeClearBtn').addEventListener('click',clearRuntimeLogs);
window.addEventListener('beforeunload',stopRuntimeLogs);

window.addEventListener('hashchange', () => switchTab(location.hash.slice(1)));
if (activeTab === 'runtime') startRuntimeLogs();
else { loadOverview(); loadOrganize(); }

// 媒体组待确认队列独立于日志页的 50 条纠正/回收操作。
(() => {
    const endpoint='/api/logs/organize/confirmations';
    const storageKey='mediaflux.logs.confirmation-review';
    const limit=1000, pageSize=20;
    const el=name=>document.getElementById('confirmationReview'+name);
    const state={selected:new Set(),batch:[],cache:new Map(),drafts:new Map(),items:[],tokens:[],
        page:1,pages:0,total:0,active:'',filters:{},counts:{},truncated:false,reviewEnabled:false,
        serial:0,previewSerial:0,preview:null,busy:false,loading:false,synced:false,timer:null};
    const statuses={pending:'待确认',queued:'已入队',running:'整理中',completed:'已完成',failed:'失败',expired:'已过期',cancelled:'已取消',unknown:'待核对',rejected:'未入队'};
    const reviewStatuses={waiting:'等待发起只读复核',pending:'复核排队中',queued:'复核排队中',running:'只读复核中',approved:'复核已有建议',abstained:'复核弃权',completed:'复核完成',failed:'复核失败',unavailable:'复核不可用',cancelled:'复核已取消'};
    const activeReviewStatuses=new Set(['pending','queued','running']);
    const resolutionStates={verified:'已核验',unresolved:'待补充证据',conflict:'存在冲突',unavailable:'资料暂不可用',pending:'待核验',not_applicable:'不涉及季集编号'};
    const resolutionReasons={
        candidate_not_revalidated:'候选详情尚未核验',
        candidate_title_mismatch:'候选标题与 TMDB 详情不一致',
        candidate_year_mismatch:'候选年份与 TMDB 详情不一致',
        source_identity_unverified:'来源与作品的对应仍需证明',
        source_title_mismatch:'文件标题与作品不一致',
        source_year_mismatch:'来源年份与作品不一致',
        source_tmdb_marker_conflict:'来源作品标记冲突',
        source_file_invalid:'来源文件信息无效',
        source_file_missing:'缺少来源文件记录',
        source_position_conflict:'来源季集编号冲突',
        source_position_invalid:'来源季集编号无效',
        source_multi_episode_file:'文件可能包含多集',
        multi_episode_file:'文件可能包含多集',
        source_position_incomplete:'来源季集信息不完整',
        episode_position_incomplete:'来源季集信息不完整',
        duplicate_source_position:'多个文件使用相同的来源季集编号',
        episode_boundary_unverified:'目标季集范围尚未核验',
        episode_title_evidence_incomplete:'缺少完整的单集题名资料',
        episode_date_evidence_incomplete:'缺少用于区分同名单集的播出日期',
        ambiguous_episode_titles:'单集题名对应多个目标条目',
        ambiguous_episode_groups:'存在多个冲突的发布顺序',
        release_order_not_proven:'无法证明发布顺序与目标季集的对应',
        standard_order_conflict:'标准季集和替代顺序均可能成立',
        standard_season_index_invalid:'标准季目录资料异常',
        standard_season_index_missing:'缺少标准季目录资料',
        target_episode_ambiguous:'目标季集对应多个条目',
        target_episode_identity_changed:'目标单集的元数据已变化',
        insufficient_evidence:'现有资料不足以确认季集对应',
        research_daily_budget:'今日季集研究额度已用完，等待额度重置',
        tmdb_request_budget:'单次元数据查询额度不足，尚未完成核验',
        review_read_budget:'本轮复核的查询额度已用完',
        research_timeout:'季集研究超时，等待服务重试',
        review_read_timeout:'本轮复核查询超时',
        tmdb_unavailable:'TMDB 暂时不可用',
        case_coverage_incomplete:'整组文件尚未全部核验',
        case_position_conflict:'整组存在重复的目标季集',
        case_file_limit:'文件组超出单次季集研究上限',
        case_file_limit_exceeded:'文件组超出复核支持的数量',
        case_file_snapshot_missing:'缺少文件组的原始快照',
        case_duplicate_file:'整组包含重复文件记录',
        case_chunking_unsupported_provider:'当前元数据来源不支持分段复核',
        case_checkpoint_invalid:'无法恢复上次的整组复核进度',
        case_snapshot_changed:'文件组已变化，需重新核验',
        case_candidate_changed:'候选作品已变化，需重新核验',
        case_metadata_changed:'作品元数据已变化，需重新核验',
        research_mapping_changed:'季集对应已变化，需重新核验',
        research_evidence_changed:'季集研究证据已变化，需重新核验',
        research_evidence_expired:'季集研究证据已过期，需重新核验',
    };
    const textValue=value=>typeof value==='object'&&value!==null?String(value.title||value.name||value.path||JSON.stringify(value)):String(value??'');
    const evidenceLabels={number:'番号',release_date:'发行日期',actors:'演员',maker:'制作商',label:'厂牌',series:'系列'};
    const evidenceValue=value=>Array.isArray(value)?value.map(textValue).join('、'):textValue(value);
    const sameEntries=(left,right)=>Array.isArray(left)&&left.length===right.length&&new Set(left.map(entry=>entry.confirmation_id)).size===right.length&&
        right.every(entry=>left.some(other=>other.confirmation_id===entry.confirmation_id&&other.candidate_index===entry.candidate_index));
    const hasCandidates=item=>Array.isArray(item.candidates)&&item.candidates.length>0;
    const canDiscoverCandidates=item=>!hasCandidates(item)&&item.can_discover_candidates===true;
    const canReview=item=>item.status==='pending'&&(hasCandidates(item)||canDiscoverCandidates(item));
    function reviewResolutionSummary(item){
        const resolution=item.review_resolution;
        if(!resolution||typeof resolution!=='object')return '';
        const parts=[];
        if(resolutionStates[resolution.identity])parts.push(`作品身份：${resolutionStates[resolution.identity]}`);
        if(resolutionStates[resolution.position])parts.push(`文件对应：${resolutionStates[resolution.position]}`);
        const missing=Array.isArray(resolution.missing_evidence)?[...new Set(resolution.missing_evidence.slice(0,8).map(
            code=>Object.hasOwn(resolutionReasons,code)?resolutionReasons[code]:'还有未归类的待核验证据',
        ))]:[];
        if(missing.length)parts.push(`仍需核对：${missing.join('；')}`);
        return parts.join(' · ');
    }
    function reviewStatusLabel(item){
        const status=item.review_status;
        if(item.status==='pending'&&item.review_phase==='daily_budget_wait')return '等待次日研究额度';
        if(item.status==='pending'&&item.review_phase==='continuation_wait')return '整组复核继续排队';
        if(item.status==='pending'&&item.review_phase==='retry_wait')return '等待自动重试';
        if(!hasCandidates(item)){
            if(canDiscoverCandidates(item)&&activeReviewStatuses.has(status)){
                return status==='running'?'Agent 正在搜索候选':'候选搜索排队中';
            }
            if(status==='abstained')return '未找到可用候选';
            if(!status||status==='waiting')return state.reviewEnabled&&canDiscoverCandidates(item)?'可搜索候选':'无候选';
        }
        return reviewStatuses[status]||'';
    }
    const title=item=>textValue(item.identity)||textValue(item.directory)||'未命名媒体组';
    const statusClass=item=>item.status==='completed'?'done':['failed','expired'].includes(item.status)?'failed':item.status==='pending'?'paused':'running';
    const localTime=value=>{const date=new Date(value);return Number.isNaN(date.getTime())?String(value):date.toLocaleString('zh-CN',{hour12:false});};
    function empty(node,icon,heading,hint){
        node.innerHTML=`<div class="confirmation-review-empty"><i data-lucide="${icon}"></i><strong>${_esc(heading)}</strong><span>${_esc(hint)}</span></div>`;
        window.renderLucideIcons?.(node);
    }
    const visible=()=>!el('Modal').hidden;
    const cleanTokens=tokens=>[...new Set((Array.isArray(tokens)?tokens:[]).filter(token=>typeof token==='string'&&token).slice(0,limit))];
    const say=(message,error=false)=>{el('State').textContent=message;el('State').classList.toggle('is-error',error);};
    function persist(){
        try{sessionStorage.setItem(storageKey,JSON.stringify({selected:[...state.selected],batch:state.batch}));}catch{/* 隐私模式仍可完成本次审阅。 */}
    }
    function invalidatePreview(){
        state.previewSerial++;
        state.preview=null;
        el('Preview').hidden=true;
        el('Submit').disabled=true;
    }
    function serverIndex(item){
        const index=item?.suggestion?.candidate_index??item?.selected_index;
        return Number.isInteger(index)&&item.candidates?.some(candidate=>candidate.index===index)?index:null;
    }
    function entryFor(item){
        const index=serverIndex(item);
        if(item?.status!=='pending'||index===null)return null;
        if(state.drafts.has(item.confirmation_id)&&state.drafts.get(item.confirmation_id)!==index)return null;
        return {confirmation_id:item.confirmation_id,candidate_index:index};
    }
    const entriesForSelection=()=>[...state.selected].map(token=>entryFor(state.cache.get(token))).filter(Boolean);
    function merge(items){
        for(const item of items){
            const previous=state.cache.get(item.confirmation_id);
            state.cache.set(item.confirmation_id,item);
            if(state.preview&&state.preview.entries.some(entry=>entry.confirmation_id===item.confirmation_id)&&
                JSON.stringify(entryFor(previous))!==JSON.stringify(entryFor(item)))invalidatePreview();
        }
        state.items=state.items.map(item=>state.cache.get(item.confirmation_id)||item);
    }
    async function request(path='',body){
        const response=await api(endpoint+path,body===undefined?{}:{method:'POST',body:JSON.stringify(body)});
        const data=await response.json();
        if(!response.ok)throw new Error(data.error||data.detail||'请求失败，请刷新后重试');
        return data;
    }
    // 冻结 token 查询不继承当前筛选；按服务端分页回读，不能用缓存授权执行。
    async function snapshot(tokens,{includeCorrectionLogs=false}={}){
        const items=[];
        for(let offset=0;offset<tokens.length;offset+=100){
            const query={confirmation_ids:tokens.slice(offset,offset+100),status:'all',page_size:100,
                ...(includeCorrectionLogs?{include_correction_logs:true}:{})};
            const data=await request('/query',query);
            items.push(...(data.items||[]));
        }
        return items;
    }
    function schedule(){
        clearTimeout(state.timer);
        if(visible())state.timer=setTimeout(()=>load(state.page,true),4000);
    }
    function controls(){
        const count=state.selected.size;
        const locked=state.busy||!state.synced;
        const selected=[...state.selected].map(token=>state.cache.get(token));
        const mayReview=selected.some(item=>!item||canReview(item));
        const mayCorrect=selected.some(item=>!item||item.status==='pending');
        el('SelectionCount').textContent=`已选 ${count} / ${limit} 组`;
        el('Clear').disabled=state.busy||!count;
        el('SelectMatching').disabled=locked||state.loading||!state.tokens.length||el('Scope').value!=='pending';
        el('Skip').disabled=locked||!count;
        el('Agent').disabled=locked||!state.reviewEnabled||!mayReview;
        el('Agent').title=!state.reviewEnabled?'当前未启用 Agent 复核':count&&!mayReview?'所选项暂无可执行的只读复核':
            '核对已有候选或为符合条件的媒体组搜索候选';
        el('Correction').hidden=!mayCorrect;
        el('Correct').disabled=locked||!mayCorrect;
        el('Prepare').disabled=locked||!count;
        el('Submit').disabled=locked||!state.preview;
        el('Refresh').disabled=state.busy||state.loading;
        el('Refresh').setAttribute('aria-busy',String(state.loading));
        el('Prev').disabled=state.busy||state.loading||state.page<=1;
        el('Next').disabled=state.busy||state.loading||state.page>=state.pages;
        el('Scope').disabled=state.busy;
        el('Filters').querySelectorAll('input,button').forEach(input=>{input.disabled=state.busy;});
        const selectable=state.items.filter(item=>item.status==='pending');
        const checked=selectable.filter(item=>state.selected.has(item.confirmation_id)).length;
        const selectPage=el('SelectPage');
        selectPage.disabled=locked||state.loading||!selectable.length;
        selectPage.checked=selectable.length>0&&checked===selectable.length;
        selectPage.indeterminate=checked>0&&checked<selectable.length;
        el('List').querySelectorAll('input[type="checkbox"]').forEach(input=>{
            const item=state.cache.get(input.dataset.token);
            input.checked=state.selected.has(input.dataset.token);
            input.disabled=state.busy||item?.status!=='pending'||(!input.checked&&count>=limit);
        });
        el('List').querySelectorAll('button').forEach(button=>{button.disabled=state.busy;});
        el('Detail').querySelectorAll('input,button').forEach(input=>{
            const item=state.cache.get(state.active);
            input.disabled=state.busy||(input.dataset.reviewAction!=='next'&&item?.status!=='pending');
            if(input.dataset.reviewAction==='save')input.disabled||=!state.drafts.has(state.active);
            if(input.dataset.reviewAction==='shared'){
                input.hidden=count<2||!state.selected.has(state.active)||item?.status!=='pending'||!item.batch_id||
                    !['','failed','abstained'].includes(item.review_status)||serverIndex(item)!==null||
                    !item.candidates?.length||!item.candidates.every(c=>c.media_type==='tv'&&c.tmdb_id);
                input.disabled||=locked||!state.drafts.has(state.active);
            }
        });
        const ready=entriesForSelection().length;
        el('Ready').innerHTML=`<strong>已选 ${count} 组 · 可确认 ${ready} 组</strong><span>未保存的选择、无建议及非待确认项不会提交。</span>`;
    }
    function renderList(){
        const list=el('List');
        if(!state.items.length){
            if(el('Scope').value==='pending')empty(list,'inbox','没有匹配的待确认媒体组','调整筛选条件后刷新。');
            else empty(list,'list-checks','此范围暂无媒体组','切换到待确认队列勾选媒体组。');
            return;
        }
        list.querySelector('.confirmation-review-empty')?.remove();
        const existing=new Map([...list.children].map(row=>[row.dataset.token,row]));
        let cursor=list.firstElementChild;
        for(const item of state.items){
            let row=existing.get(item.confirmation_id);
            if(!row){
                row=document.createElement('article');row.className='confirmation-review-row';row.dataset.token=item.confirmation_id;
                row.innerHTML='<label class="confirmation-review-check"><input type="checkbox"></label><button type="button" class="confirmation-review-open"><strong></strong><small></small><span class="confirmation-review-row-status"></span></button>';
            }
            const checkbox=row.querySelector('input');checkbox.dataset.token=item.confirmation_id;
            checkbox.setAttribute('aria-label','选择待确认媒体组 '+title(item));
            const button=row.querySelector('button');button.dataset.token=item.confirmation_id;
            button.setAttribute('aria-label','审阅 '+title(item));button.setAttribute('aria-current',String(state.active===item.confirmation_id));
            row.classList.toggle('is-active',state.active===item.confirmation_id);
            button.querySelector('strong').textContent=title(item);
            const context=[item.source,item.reason].filter(Boolean).join(' · ');
            button.querySelector('small').textContent=context;button.querySelector('small').title=context;
            const index=serverIndex(item);
            const statusMarkup=`<span class="status-pill ${statusClass(item)}">${_esc(statuses[item.status]||item.status)}</span><span>${_esc(reviewStatusLabel(item)||(index!==null?(item.suggestion?.source==='human'?'已保存人工选择':'已有候选建议'):'等待选择'))}</span>`;
            const statusNode=button.querySelector('.confirmation-review-row-status');
            if(statusNode.innerHTML!==statusMarkup)statusNode.innerHTML=statusMarkup;
            if(row!==cursor)list.insertBefore(row,cursor);
            cursor=row.nextElementSibling;existing.delete(item.confirmation_id);
        }
        existing.forEach(row=>row.remove());
    }
    function renderDetail(){
        const item=state.cache.get(state.active), detail=el('Detail');
        if(!item){
            if(state.items.length)empty(detail,'mouse-pointer-click','选择一个媒体组','从左侧队列打开媒体组，查看文件与候选作品。');
            else empty(detail,'folder-search','暂无可审阅的媒体组','光鸭整理无法自动确定作品时，媒体组会进入待确认队列。');
            delete detail.dataset.signature;return;
        }
        const draft=state.drafts.has(item.confirmation_id)?state.drafts.get(item.confirmation_id):serverIndex(item);
        const signature=JSON.stringify([item,draft,state.reviewEnabled]);
        if(detail.dataset.signature===signature)return;
        detail.dataset.signature=signature;
        const suggestion=item.suggestion;
        const files=Array.isArray(item.files)?item.files:[];
        const candidates=Array.isArray(item.candidates)?item.candidates:[];
        const reviewing=activeReviewStatuses.has(item.review_status);
        const canSearch=state.reviewEnabled&&canDiscoverCandidates(item)&&!reviewing;
        const emptyCandidates=item.status!=='pending'?'没有可选候选。':canSearch?
            '没有可选候选。勾选此组，可用「Agent 只读复核」搜索候选，或点击「纠正识别」重新查找作品。':
            '没有可选候选。勾选需要处理的媒体组，点击「纠正识别」重新查找作品。';
        const reviewStarted=Boolean(item.review_status&&item.review_status!=='waiting');
        const suggestionTitle=suggestion?.source==='human'?'已保存人工选择':suggestion?
            (item.review_only===true?'Agent 候选建议（只读）':'Agent 候选建议'):
            (reviewStarted?reviewStatusLabel(item):'')||(candidates.length?'尚无候选建议':'Agent 复核结果');
        const retryWaiting=item.status==='pending'&&['retry_wait','daily_budget_wait','continuation_wait'].includes(item.review_phase);
        const resolutionSummary=reviewResolutionSummary(item);
        const reviewSummary=retryWaiting?`${item.review_summary||'正在等待自动继续。'}${item.review_retry_at?` 继续时间：${item.review_retry_at}`:''}`:reviewing?'':suggestion?.summary||item.review_summary||
            (candidates.length&&!reviewStarted?(state.reviewEnabled?'选择候选，或对已选媒体组发起 Agent 只读复核。':'请核对后选择候选。'):'');
        detail.innerHTML=`<h3>${_esc(title(item))}</h3>
            <div class="confirmation-review-context"><span class="status-pill ${statusClass(item)}">${_esc(statuses[item.status]||item.status)}</span><span>${_esc(item.source||'未知来源')}</span><span>任务 ${_esc(item.task_id||'—')}</span></div>
            <code class="confirmation-review-path">${_esc(textValue(item.directory))}</code>
            <dl class="confirmation-review-facts"><div><dt>待确认原因</dt><dd>${_esc(item.reason||'未提供')}</dd></div>${item.expires_at?`<div><dt>有效期至</dt><dd>${_esc(localTime(item.expires_at))}</dd></div>`:''}</dl>
            ${item.error?`<p class="confirmation-review-error">${_esc(item.error)}</p>`:''}
            <details class="confirmation-review-files"><summary>查看 ${files.length} 个文件及季集信息</summary><ul>${files.map(file=>`<li>${_esc(file.name||textValue(file))}${file.season!=null?` · 第 ${_esc(file.season)} 季`:''}${file.episode!=null?`第 ${_esc(file.episode)} 集`:''}</li>`).join('')}</ul></details>
            ${candidates.length||reviewStarted||reviewSummary?`<div class="confirmation-review-suggestion"><strong>${_esc(suggestionTitle)}</strong>${_esc(reviewSummary)}</div>`:''}
            ${resolutionSummary?`<div class="confirmation-review-suggestion"><strong>核验进度</strong>${_esc(resolutionSummary)}</div>`:''}
            ${item.downstream&&Object.keys(item.downstream).length?`<div class="confirmation-review-downstream"><strong>STRM / 媒体库后续</strong>${Object.entries(item.downstream).filter(([,value])=>value!==''&&value!==null).map(([key,value])=>`<p>${_esc(({strm:'STRM',media_refresh:'媒体库刷新',media_library:'媒体库',library:'媒体库',partial:'部分完成',status:'状态',error:'错误',message:'说明'})[key]||key)}：${_esc(typeof value==='boolean'?(value?'是':'否'):evidenceValue(value))}</p>`).join('')}</div>`:''}
            <fieldset class="confirmation-review-candidates"><legend>候选作品 · 不会默认选择第一项</legend>${candidates.map(candidate=>`<label class="confirmation-review-candidate${draft===candidate.index?' is-selected':''}"><input type="radio" name="confirmation-review-candidate" value="${_attr(candidate.index)}" aria-label="选择候选 ${_attr(candidate.title)} (${_attr(candidate.year||'年份未知')})"${draft===candidate.index?' checked':''}><span class="confirmation-review-candidate-body"><strong>${_esc(candidate.title||'未命名候选')} ${_esc(candidate.year||'')}</strong><small>${_esc(candidate.provider||'')} · ${_esc(candidate.external_id||candidate.tmdb_id||'')} · ${_esc(candidate.media_type||'')}</small><span class="confirmation-review-evidence">${Object.entries(candidate.evidence||{}).filter(([,value])=>value!=null&&evidenceValue(value)).map(([key,value])=>`<small>${_esc(evidenceLabels[key]||key)}：${_esc(evidenceValue(value))}</small>`).join('')}</span></span></label>`).join('')||`<p class="confirmation-review-note">${emptyCandidates}</p>`}</fieldset>
            <button type="button" class="jump-btn" data-review-action="shared" hidden>在勾选项中预览同剧共同选择</button>
            <div class="confirmation-review-savebar"><button type="button" class="jump-btn" data-review-action="save">保存并下一条</button><button type="button" class="jump-btn" data-review-action="next">下一条 / 暂留待确认</button><button type="button" class="jump-btn" data-review-action="skip" title="结束此组待确认，文件保持原位">跳过此组</button></div>`;
    }
    function render(){
        renderList();renderDetail();controls();
        el('PageInfo').textContent=`共 ${state.total} 组 · ${state.page} / ${Math.max(1,state.pages)} 页`;
        const counts=Object.entries(state.counts).map(([key,count])=>`${statuses[key]||key} ${count}`).join(' · ')+(state.truncated?' · 超过 1000 组，最多选择前 1000 组':'');
        el('Counts').textContent=counts;el('Counts').title=counts;
    }
    async function load(page=state.page,quiet=false){
        if(!visible()||state.busy||(quiet&&state.loading)){schedule();return;}
        const serial=++state.serial;
        if(page!==state.page)state.active='';
        state.page=page;state.loading=true;controls();el('List').setAttribute('aria-busy','true');
        const scope=el('Scope').value;
        const frozen=scope==='batch'?state.batch:[...state.selected];
        const params=new URLSearchParams({status:scope==='pending'?'pending':'all',page:String(page),page_size:String(pageSize)});
        if(scope==='pending')Object.entries(state.filters).forEach(([key,value])=>{if(value)params.set(key,value);});
        try{
            const data=scope==='pending'?await request('?'+params):frozen.length?
                await request('/query',{confirmation_ids:frozen,status:'all',page,page_size:pageSize}):{items:[],total:0,pages:0,confirmation_ids:[],counts:{}};
            if(serial!==state.serial||!visible())return;
            if(page>Math.max(1,Number(data.pages)||0)){
                state.loading=false;
                return load(Math.max(1,Number(data.pages)||0),quiet);
            }
            // pending 队列中的项入队后会消失，详情仍回读其真实运行状态。
            const active=state.active;
            let activeItems=[];
            if(active&&!(data.items||[]).some(item=>item.confirmation_id===active))activeItems=await snapshot([active]);
            if(serial!==state.serial||!visible())return;
            merge([...(data.items||[]),...activeItems]);
            state.items=data.items||[];state.tokens=cleanTokens(data.confirmation_ids);state.total=Number(data.total)||0;
            state.pages=Number(data.pages)||0;state.page=Number(data.page)||page;state.counts=data.counts||{};
            state.truncated=Boolean(data.selection_truncated);state.reviewEnabled=Boolean(data.review_enabled);
            state.synced=true;
            if(!state.active||!state.cache.get(state.active))state.active=state.items[0]?.confirmation_id||'';
            render();
            if(!quiet)say(state.truncated?'匹配超过 1000 组，本次上限 1000 组；可细化筛选继续审阅。':'已同步服务器状态。');
        }catch(error){if(serial===state.serial)say(`刷新失败：${error.message}。已保留列表与选择，请重试。`,true);}
        finally{if(serial===state.serial){state.loading=false;el('List').setAttribute('aria-busy','false');controls();schedule();}}
    }
    function selectionChanged(){
        invalidatePreview();persist();render();
        if(el('Scope').value==='selected')load(1);
    }
    async function act(work){
        if(state.busy||!state.synced)return;
        state.busy=true;state.loading=false;++state.serial;clearTimeout(state.timer);controls();
        try{await work();}catch(error){say(error.message||'操作失败，请刷新后重试',true);}
        finally{state.busy=false;el('List').setAttribute('aria-busy','false');if(visible()){render();if(!state.synced)load();else schedule();}}
    }
    async function returnFromCorrection(tokens){
        if(!visible())return;
        const restoreFocus=document.activeElement===el('Correct');
        await act(async()=>{
            const serial=state.serial;
            const items=await snapshot(tokens);
            if(serial!==state.serial||!visible())return;
            merge(items);
            const completed=items.filter(item=>item.status==='completed');
            for(const item of completed){
                state.selected.delete(item.confirmation_id);
                state.drafts.delete(item.confirmation_id);
            }
            persist();
            const pending=items.filter(item=>item.status==='pending').length;
            say(`已同步所选组，${completed.length} 组已完成，${pending} 组仍待确认。`);
        });
        if(!visible())return;
        await load(state.page,true);
        if(restoreFocus&&document.activeElement===document.body){
            (el('Correct').disabled?el('Refresh'):el('Correct')).focus({preventScroll:true});
        }
    }
    // 与 Telegram 每组的终止按钮一致：无元数据组“跳过此组”、有候选组“暂不处理”；文件保持原位，日志标记为跳过。
    async function skip(tokens){
        invalidatePreview();
        const data=await request('/skip',{confirmation_ids:tokens});
        const results=Array.isArray(data.items)?data.items:[];
        const skipped=new Set(results.filter(item=>item.skipped).map(item=>item.confirmation_id));
        const order=state.selected.has(state.active)?[...state.selected]:state.items.map(item=>item.confirmation_id);
        const index=order.indexOf(state.active);
        if(skipped.has(state.active))state.active=order.slice(index+1).concat(order.slice(0,index)).find(token=>!skipped.has(token))||'';
        skipped.forEach(token=>{state.selected.delete(token);state.drafts.delete(token);});
        persist();
        const failed=results.filter(item=>!item.skipped);
        const message=`已跳过 ${data.skipped||0} 组，文件保持原位，日志标记为“跳过”${failed.length?`；${failed.length} 组未跳过：${failed[0].error||'状态已变化'}`:''}。以后重新执行整理时仍会再次识别。`;
        say(message,failed.length>0);
        try{merge(await snapshot(tokens));}
        catch(error){say(`${message} 状态回读失败：${error.message}，请刷新核对。`,true);}
        if(skipped.size)await Promise.all([loadOverview(),loadOrganize(organizePage)]);
    }
    async function saveShared(token,index,trigger){
        const serial=state.serial,anchor=state.cache.get(token);
        const candidate=anchor.candidates.find(c=>c.index===index);
        // 其他尚未保存的草稿不参加共同选择。服务器按实际文件、批次和候选重新分组。
        const scope=new Set([...state.selected].filter(id=>id===token||!state.drafts.has(id)));
        if(scope.size<2)throw new Error('其他勾选组已有未保存的选择，请先逐组核对。');
        const body={confirmation_ids:[...scope],confirmation_id:token,tmdb_id:String(candidate.tmdb_id)};
        const group=await request('/selection/shared',body);
        if(serial!==state.serial||!visible())return;
        const members=group.members||[],tokens=cleanTokens(members.map(m=>m.confirmation_id));
        if(!group.digest||group.saved||!tokens.includes(token)||tokens.length<2||tokens.length!==members.length||
            !tokens.every(id=>scope.has(id))||group.batch_id!==anchor.batch_id||group.task_id!==anchor.task_id||
            group.source!==anchor.source||group.candidate?.tmdb_id!==body.tmdb_id||group.candidate.title!==candidate.title||
            String(group.candidate.year||'')!==String(candidate.year||'')){
            throw new Error('共同选择范围或候选已变化，请刷新后重新核对。');
        }
        const details=members.map((m,i)=>`${i+1}. ${m.directory} · ${m.file_count} 个文件`).join('\n');
        const message=`为下列 ${tokens.length} 组、共 ${group.file_count} 个文件选择《${candidate.title}》${candidate.year||''}（TMDB ${body.tmdb_id}）。\n`+
            `来源：${group.source} · 任务 ${group.task_id}\n待确认原因：${group.reason}\n`+
            `仅保存草稿，其他 ${state.selected.size-tokens.length} 组不变。整理前仍须预览并确认。\n\n${details}`;
        const confirmed=await appConfirm({title:'共同选择剧集作品',message,confirmText:'保存共同选择',trigger});
        if(!confirmed||serial!==state.serial||!visible())return;
        const result=await request('/selection/shared',{...body,digest:group.digest});
        if(!result.saved||result.digest!==group.digest)throw new Error('未能核实共同选择的保存结果，请刷新核对。');
        const items=await snapshot(tokens);merge(items);
        const verified=new Set(items.filter(item=>item.suggestion?.source==='human'&&
            item.candidates.some(c=>c.index===serverIndex(item)&&String(c.tmdb_id)===body.tmdb_id)).map(item=>item.confirmation_id));
        if(!tokens.every(id=>verified.has(id)))throw new Error('部分草稿未能从服务器读回，请刷新核对。');
        state.drafts.delete(token);
        say(`已保存 ${tokens.length} 组共同选择，尚未执行整理。其他勾选项保持原样。`);
    }
    async function next(){
        const scope=el('Scope');
        const order=scope.value==='selected'?state.tokens:
            state.selected.has(state.active)?[...state.selected]:state.items.map(item=>item.confirmation_id);
        const token=order[order.indexOf(state.active)+1];
        if(token){
            const items=await snapshot([token]);
            if(!state.items.some(item=>item.confirmation_id===token)){
                const selected=scope.value==='selected'?state.tokens:(await request('/query',{
                    confirmation_ids:[...state.selected],status:'all',page_size:1,
                })).confirmation_ids;
                scope.value='selected';
                state.page=Math.max(1,Math.floor(selected.indexOf(token)/pageSize)+1);
                // 外层 act 解锁后再加载新页。
                setTimeout(()=>load(state.page),0);
            }
            merge(items);state.active=token;
        }else if(state.page<state.pages){state.active='';setTimeout(()=>load(state.page+1),0);}
        else say('已到本次列表末尾；未选择的媒体组继续保留待确认。');
    }
    const modal=createAppModal(el('Modal'),{onRequestClose:({close})=>{
        ++state.serial;state.loading=false;clearTimeout(state.timer);invalidatePreview();persist();close();
    }});
    function open(restored=false){
        invalidatePreview();state.synced=false;
        if(restored)el('Scope').value=state.batch.length?'batch':'selected';
        else if(!state.selected.size&&!state.batch.length){
            const params=new URLSearchParams(location.search);
            el('Task').value=params.get('task_id')||'';
            el('Source').value=params.get('source')||'';
            el('Reason').value=params.get('reason')||'';
            el('Query').value=document.getElementById('orgKeyword').value.trim();
            state.filters={task_id:el('Task').value,source:el('Source').value,reason:el('Reason').value,q:el('Query').value};
        }
        modal.open(document.getElementById('organizeConfirmationReviewBtn'));load();
    }
    document.getElementById('organizeConfirmationReviewBtn').addEventListener('click',()=>open());
    el('Filters').addEventListener('submit',event=>{
        event.preventDefault();if(state.busy)return;
        state.filters=Object.fromEntries(new FormData(event.currentTarget).entries());
        Object.keys(state.filters).forEach(key=>state.filters[key]=state.filters[key].trim());
        state.active='';el('Scope').value='pending';invalidatePreview();load(1);
    });
    el('Scope').addEventListener('change',()=>{state.active='';invalidatePreview();load(1);});
    el('Refresh').addEventListener('click',()=>load());
    el('Prev').addEventListener('click',()=>load(state.page-1));
    el('Next').addEventListener('click',()=>load(state.page+1));
    el('List').addEventListener('change',event=>{
        const input=event.target;if(!input.matches('input[type="checkbox"]')||state.busy)return;
        if(input.checked){if(state.selected.size<limit)state.selected.add(input.dataset.token);}
        else state.selected.delete(input.dataset.token);
        selectionChanged();
    });
    el('List').addEventListener('click',event=>{
        const button=event.target.closest('button[data-token]');if(!button||state.busy)return;
        state.active=button.dataset.token;render();
        if(matchMedia('(max-width: 640px)').matches)el('Detail').scrollIntoView({block:'start'});
    });
    el('SelectPage').addEventListener('change',event=>{
        for(const item of state.items.filter(item=>item.status==='pending')){
            if(event.target.checked){if(state.selected.size<limit)state.selected.add(item.confirmation_id);}
            else state.selected.delete(item.confirmation_id);
        }
        selectionChanged();
    });
    el('SelectMatching').addEventListener('click',()=>{
        const combined=[...new Set([...state.selected,...state.tokens])];
        state.selected=new Set(combined.slice(0,limit));selectionChanged();
        say(state.truncated||combined.length>limit?'已选 1000 组，达到本次上限；其余匹配请细化筛选或下批处理。':`已选择 ${state.selected.size} 个媒体组，包含全部当前匹配，可跨页审阅。`);
    });
    el('Clear').addEventListener('click',()=>{state.selected.clear();selectionChanged();say('已清空选择，服务器上的人工选择和批次继续保留。');});
    el('Detail').addEventListener('change',event=>{
        if(!event.target.matches('input[type="radio"]'))return;
        const item=state.cache.get(state.active);
        if(item?.status!=='pending'||state.busy)return;
        state.drafts.set(state.active,Number(event.target.value));invalidatePreview();
        event.target.closest('fieldset').querySelectorAll('label').forEach(label=>label.classList.toggle('is-selected',label.querySelector('input').checked));
        // 记录当前 DOM 的新签名，后台刷新无需重建用户正在操作的候选。
        el('Detail').dataset.signature=JSON.stringify([item,state.drafts.get(state.active),state.reviewEnabled]);
        controls();
        const shared=el('Detail').querySelector('[data-review-action="shared"]');
        say(shared&&!shared.hidden?'可单独保存，或预览勾选项中能共同选择这部剧的目录。':
            '候选尚未保存，请点击“保存并下一条”；预览不会使用未保存的选择。');
    });
    el('Detail').addEventListener('click',event=>{
        const button=event.target.closest('button'),action=button?.dataset.reviewAction;if(!action)return;
        // 跳过的组离开待确认队列：结束后静默回读列表，保留跳过结果提示。
        act(async()=>{
            if(action==='next'){await next();return;}
            if(action==='skip'){await skip([state.active]);return;}
            const token=state.active,index=state.drafts.get(token);
            if(!Number.isInteger(index))return;
            invalidatePreview();
            if(action==='shared'){await saveShared(token,index,button);return;}
            await request('/selection',{confirmation_id:token,candidate_index:index});
            const items=await snapshot([token]);merge(items);
            const saved=items.find(item=>item.confirmation_id===token);
            if(saved?.suggestion?.source!=='human'||serverIndex(saved)!==index)throw new Error('选择已提交，尚未从服务器读回人工选择，请刷新核实');
            state.drafts.delete(token);say('人工选择已保存，尚未执行整理。');await next();
        }).then(()=>{if(action==='skip')load(state.page,true);});
    });
    el('Skip').addEventListener('click',()=>act(async()=>{
        const items=await snapshot([...state.selected]);merge(items);
        const eligible=items.filter(item=>item.status==='pending').map(item=>item.confirmation_id);
        if(!eligible.length){say('所选媒体组均已不在待确认状态，无需跳过。');return;}
        const confirmed=await appConfirm({title:'批量跳过待确认',message:`将结束 ${eligible.length} 组待确认：文件保持原位，日志标记为“跳过”，不会移动或删除任何文件。以后重新执行整理时仍会再次识别。`,confirmText:'批量跳过',trigger:el('Skip')});
        if(!confirmed)return;
        await skip(eligible);
    }).then(()=>load(state.page,true)));
    el('Agent').addEventListener('click',()=>act(async()=>{
        invalidatePreview();
        say('正在核对所选组的复核资格…');
        const tokens=[...state.selected],items=await snapshot(tokens);merge(items);
        const pending=items.filter(item=>item.status==='pending');
        const reviewable=pending.filter(canReview);
        const eligible=reviewable.filter(item=>item.suggestion?.source!=='human');
        if(!eligible.length){
            say(pending.length&&!reviewable.length?'所选待确认组无法由 Agent 搜索候选，可用「纠正识别」查找作品。':
                '没有需要复核的待确认项；人工选择、已排队及已完成项已保留。');
            return;
        }
        const discoverCount=eligible.filter(canDiscoverCandidates).length;
        const confirmation_ids=eligible.map(item=>item.confirmation_id);
        say(discoverCount?`正在请求只读复核，${discoverCount} 组将搜索候选…`:'正在请求只读复核…');
        const data=await request('/review',{confirmation_ids});
        const requested=data.requested??eligible.length;
        const ineligibleCount=pending.length-reviewable.length;
        const message=[`已请求 ${requested} 组只读复核`,
            discoverCount&&requested===eligible.length?`其中 ${discoverCount} 组将搜索候选`:'',
            data.unchanged?`${data.unchanged} 组保持原状态`:'',
            data.unavailable?`${data.unavailable} 组当前无法复核`:'',
            ineligibleCount?`${ineligibleCount} 组无候选且不具备搜索资格`:'',
        ].filter(Boolean).join('，')+'。状态会自动刷新。';
        say(message,!requested&&Boolean(data.unavailable));
        try{merge(await snapshot(confirmation_ids));}
        catch(error){say(`${message} 读取复核状态失败：${error.message}`,true);}
    }));
    el('Correct').addEventListener('click',()=>act(async()=>{
        const tokens=[...state.selected];
        const serial=state.serial;
        const items=await snapshot(tokens,{includeCorrectionLogs:true});
        if(serial!==state.serial||!visible())return;
        const byToken=new Map(items.map(item=>[item.confirmation_id,item]));
        merge(items);
        const fileCount=items.reduce((count,item)=>count+(item.files?.length||0),0);
        if(fileCount>50){
            const hint=items.some(item=>item.files?.length>50)
                ?'单组超过上限，请到整理日志分批勾选视频，再点「批量纠正识别」。'
                :'请减少选择的媒体组。';
            throw new Error(`所选媒体组共 ${fileCount} 个视频，单次纠正最多 50 条日志。${hint}`);
        }
        const logs=new Map();
        for(const token of tokens){
            const item=byToken.get(token);
            const label=title(item||state.cache.get(token)||{identity:token});
            if(item?.status!=='pending')throw new Error(`「${label}」已不在待确认队列，请刷新并调整选择。`);
            const ids=item.log_ids;
            if(!Array.isArray(ids)||!ids.length||ids.length!==item.files?.length||ids.some(id=>!Number.isSafeInteger(id)||id<1)){
                throw new Error(`「${label}」缺少完整的关联日志，无法整组纠正。若有部分失败，请按回执中的日志编号在整理日志里单独重试失败项。`);
            }
            for(const id of ids){
                if(logs.has(id))throw new Error('所选媒体组关联了重复日志，请刷新并核对选择。');
                logs.set(id,token);
            }
        }
        const rows=await Promise.all([...logs].map(([id,token])=>readOrganizeDetail(id,token)));
        if(serial!==state.serial||!visible())return;
        const blocked=rows.find(row=>!row.allowed_actions?.search||!row.allowed_actions?.reorganize||!Number.isSafeInteger(row.version));
        if(blocked)throw new Error(`日志 #${blocked.id} 无法纠正：${blocked.safety_notice||'当前状态不允许纠正，请刷新后核对。'}`);
        invalidatePreview();
        onOrganizeDetailClose=()=>returnFromCorrection(tokens);
        if(rows.length===1)await openOrganizeDetail(rows[0].id,el('Correct'),rows[0]);
        else await openBatchCorrection(rows,el('Correct'),rows[0]);
    }));
    el('Prepare').addEventListener('click',()=>act(async()=>{
        invalidatePreview();const serial=state.previewSerial;
        const tokens=[...state.selected],items=await snapshot(tokens);
        // 缺失或过期 token 不沿用旧缓存中的建议。
        tokens.forEach(token=>state.cache.delete(token));merge(items);
        if(serial!==state.previewSerial||!visible())return;
        const entries=entriesForSelection();
        if(!entries.length){say('没有可确认项：请先获得候选建议或保存人工选择；其余继续待确认。',true);return;}
        const data=await request('/preview',{entries});
        if(serial!==state.previewSerial||!visible())return;
        if(!data.digest||!sameEntries(data.entries,entries))throw new Error('预览与当前选择不一致，请重新预览');
        if(!Array.isArray(data.items)||data.items.length!==entries.length||new Set(data.items.map(item=>item.confirmation_id)).size!==entries.length||data.items.some(item=>item.error||!entries.some(entry=>entry.confirmation_id===item.confirmation_id)))throw new Error('部分媒体组无法预览，请刷新后检查');
        state.preview={entries,digest:data.digest};
        const skipped=tokens.length-entries.length;
        el('PreviewSummary').textContent=`本次确认 ${entries.length} 组，各自使用下列候选；${skipped} 组不提交，其中仍待确认的项继续保留。`;
        el('PreviewNote').textContent=data.note||'仅预览媒体目录；完整分类层级与文件名以后台整理规则为准。';
        el('PreviewItems').innerHTML=data.items.map(item=>{
            const candidate=item.candidate||{};
            const position=(season,episode)=>`S${season==null?'?':String(season).padStart(2,'0')}E${episode==null?'?':String(episode).padStart(2,'0')}`;
            const mappings=(item.episode_mappings||[]).map(mapping=>`<p class="confirmation-review-episode-map">${_esc(item.files?.[mapping.file_index]?.name||`文件 ${mapping.file_index+1}`)}：${_esc(position(mapping.source_season,mapping.source_episode))} → ${_esc(position(mapping.target_season,mapping.target_episode))}</p>`).join('');
            return `<article><span>${_esc(title(item))}</span><strong>${_esc(candidate.title||textValue(candidate))} ${_esc(candidate.year||'')}</strong><span>${_esc(candidate.provider||'')} · ${_esc(candidate.external_id||candidate.tmdb_id||'')}</span><p>源目录：${_esc(textValue(item.directory))}</p><p>媒体目录：${_esc(textValue(item.target)||'暂无法确定，后台整理时计算')}</p><p>文件：${_esc((item.files||[]).map(file=>file.name||textValue(file)).join('、')||'未提供文件明细')}</p>${mappings}</article>`;
        }).join('');
        el('Preview').hidden=false;el('Preview').scrollIntoView({block:'nearest'});
        say(`预览已就绪：${entries.length} 组可确认，${skipped} 组不提交。请核对各自作品与目录。`);
    }));
    el('Submit').addEventListener('click',()=>act(async()=>{
        const preview=state.preview;if(!preview)return;
        // 点击确认后仍核实服务器状态；刷新恢复绝不自动重放此 POST。
        const items=await snapshot(preview.entries.map(entry=>entry.confirmation_id));
        const current=new Map(items.map(item=>[item.confirmation_id,item]));merge(items);
        if(preview!==state.preview||preview.entries.some(entry=>JSON.stringify(entryFor(current.get(entry.confirmation_id)))!==JSON.stringify(entry))){
            invalidatePreview();say('服务器状态或候选已变化，请重新预览；已完成项不会重复提交。',true);return;
        }
        invalidatePreview();state.batch=preview.entries.map(entry=>entry.confirmation_id);persist();
        let data;
        try{data=await request('/submit',preview);}
        catch(error){el('Scope').value='batch';state.active='';say(`提交状态待核实：${error.message}。请刷新当前批次，系统不会自动重试。`,true);return;}
        merge((data.items||[]).map(receipt=>({...state.cache.get(receipt.confirmation_id),...receipt})));
        el('Scope').value='batch';state.active='';state.page=1;
        say(data.uncertain_summary||`后台已接收 ${data.accepted??0} 组${data.failed?`，${data.failed} 组未入队`:''}；运行状态会自动刷新。`,Boolean(data.failed));
        // 保留回执供网络刷新失败时核对；最终以服务器查询状态恢复。
        state.items=state.batch.map(token=>state.cache.get(token)).filter(Boolean);render();
        setTimeout(()=>load(1,true),0);
    }));
    try{
        const stored=JSON.parse(sessionStorage.getItem(storageKey)||'{}');
        state.selected=new Set(cleanTokens(stored.selected));state.batch=cleanTokens(stored.batch);
    }catch{/* 无效会话数据不提供执行授权。 */}
    if(state.selected.size||state.batch.length)open(true);
})();
