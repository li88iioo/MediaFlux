(function(){
    const form=document.getElementById('strmForm');
    const configFields=form.querySelector('[data-config-fields]');
    const configReady=()=>!configFields.disabled;
    const input=document.getElementById('strmSourceDirs');
    const cron=document.getElementById('strmCron');
    const metadata=document.getElementById('strmMetadataEnabled');
    const videoExtsInput=document.getElementById('strmVideoExts');
    const metadataExtsInput=document.getElementById('strmMetadataExts');
    const videoExtsBox=document.getElementById('strmVideoExtsTagBox');
    const metadataExtsBox=document.getElementById('strmMetadataExtsTagBox');
    const strmBaseUrlInput=document.getElementById('strmBaseUrl');
    const strmBaseUrlDetectBtn=document.getElementById('detectStrmBaseUrlBtn');
    const strmBaseUrlCandidates=document.getElementById('strmBaseUrlCandidates');
    const strmBaseUrlState=document.getElementById('strmBaseUrlState');
    const strmBaseUrlRefresh=document.getElementById('strmBaseUrlRefresh');
    const strmBaseUrlRefreshTitle=document.getElementById('strmBaseUrlRefreshTitle');
    const strmBaseUrlRefreshText=document.getElementById('strmBaseUrlRefreshText');
    const refreshStrmBaseUrlBtn=document.getElementById('refreshStrmBaseUrlBtn');
    const runStrmFullBtn=document.getElementById('runStrmFullBtn');
    const cancelMetadataBtn=document.getElementById('cancelStrmMetadataBacklogBtn');
    let metadataCancelBusy=false;
    let metadataCancellable=0;
    const runDetailCard=document.getElementById('strmRunDetailCard');
    const failureLedgerCard=document.getElementById('strmFailureLedgerCard');
    const syncActions=document.getElementById('strmSyncActions');
    const runDetailContent=document.getElementById('strmRunDetailContent');
    const runDetailStatus=document.getElementById('strmRunDetailStatus');
    const runDetailId=document.getElementById('strmRunDetailId');
    const runDetailReasons=document.getElementById('strmRunDetailReasons');
    const runDetailNext=document.getElementById('strmRunDetailNext');
    const runDetailSchedule=document.getElementById('strmRunDetailSchedule');
    const runDetailClose=document.getElementById('strmRunDetailClose');
    const runDetailRefreshBtn=document.getElementById('refreshStrmRunDetailBtn');
    const historyList=document.getElementById('strmHistoryList');
    const historyRefresh=document.getElementById('refreshStrmHistoryBtn');
    const historyPrev=document.getElementById('strmHistoryPrev');
    const historyNext=document.getElementById('strmHistoryNext');
    const historyMore=document.getElementById('strmHistoryMore');
    const clearHistoryBtn=document.getElementById('clearStrmHistoryBtn');
    const clearRunBtn=document.getElementById('clearStrmRunBtn');
    const HISTORY_PAGE_SIZE=6;
    let historyPage=1;
    let historyPages=1;
    let historyStamp='';
    let historyClear=null;
    let detailModal=null;
    let selectedRunId=null;
    let selectedRun=null;
    const historyGate=createDraftRequestGate(()=>null);
    const detailGate=createDraftRequestGate(()=>selectedRunId);
    const diagnosticResult=document.getElementById('strmIndexDiagnosticResult');
    const diagnosticState=document.getElementById('strmIndexDiagnosticState');
    const diagnosticRefreshBtn=document.getElementById('refreshStrmIndexDiagnosticBtn');
    const diagnosticCleanupBtn=document.getElementById('cleanupStrmTestIndexesBtn');
    const failureList=document.getElementById('strmFailureList');
    const failureState=document.getElementById('strmFailureState');
    const failureSourceFilter=document.getElementById('strmFailureSourceFilter');
    const failureActionFilter=document.getElementById('strmFailureActionFilter');
    const failureStatusFilter=document.getElementById('strmFailureStatusFilter');
    const retrySelectedBtn=document.getElementById('retrySelectedStrmFailuresBtn');
    const retryAllBtn=document.getElementById('retryAllStrmFailuresBtn');
    const selectAllCheckbox=document.getElementById('selectAllStrmFailures');
    const selectAllLabel=document.getElementById('selectAllLabel');
    const clearFailuresBtn=document.getElementById('clearStrmFailuresBtn');
    const selectedFailuresCount=document.getElementById('selectedFailuresCount');
    const failureSelectionStats=document.getElementById('strmFailureSelectionStats');
    const failurePageInfo=document.getElementById('strmFailurePageInfo');
    const failurePrevBtn=document.getElementById('strmFailurePrev');
    const failureNextBtn=document.getElementById('strmFailureNext');
    let failurePage=1;const FAILURE_PAGE_SIZE=100;let failureTotalPages=1;let failureTotalCount=0;
    let sources=[];let pollTimer=null;let diagnosticSnapshot=null;let diagnosticLoading=false;let diagnosticCleanupBusy=false;let failureSnapshot=[];let failureSummary={};let failureLoading=false;let failureRetrying=false;let selectedFailures=new Set();let failureRequestGeneration=0;let failureAbortController=null;
    const STRM_STATUS_POLL_MS=2500;
    const STRM_STATUS_RETRY_MS=5000;
    let statusShouldPoll=false;
    let statusRequestSerial=0;
    let statusAbortController=null;
    let lastStatusProgressText='';
    const strmTabs=[...document.querySelectorAll('.strm-tab-btn')];
    const strmPanels=[...document.querySelectorAll('.strm-tab-panel')];
    const validStrmTabs=new Set(strmTabs.map(button=>button.dataset.tab));
    const strmLoadedTabs=new Set();
    let activeStrmTab='config';
    let strmSyncRunning=false;
    let baseUrlRefreshPending=false;
    let baseUrlRefreshAwaitingRun=false;
    let baseUrlRefreshBaselineRunId=0;
    let lastKnownStrmRunId=0;

    const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

    function activateStrmTab(tab,{focus=false,updateHash=true}={}){
        const normalized=validStrmTabs.has(tab)?tab:'config';
        const changed=activeStrmTab!==normalized;
        activeStrmTab=normalized;
        strmTabs.forEach(button=>{
            const active=button.dataset.tab===normalized;
            button.classList.toggle('active',active);
            button.setAttribute('aria-selected',String(active));
            button.tabIndex=active?0:-1;
            if(active&&focus)button.focus({preventScroll:true});
        });
        strmPanels.forEach(panel=>{panel.hidden=panel.id!==`strmTab_${normalized}`;});
        if(updateHash){
            const url=new URL(window.location.href);
            url.searchParams.delete('run_id');
            url.hash=normalized==='config'?'':normalized;
            window.history.replaceState(window.history.state,'',`${url.pathname}${url.search}${url.hash}`);
        }
        if(document.documentElement?.dataset)delete document.documentElement.dataset.strmInitialTab;
        if(changed&&normalized==='schedule'){
            historyStamp='';
            void loadHistory();
        }else if(changed){
            stopStatusPolling({abort:true});
            historyGate.invalidate();
        }
        if(changed||!strmLoadedTabs.has(normalized))ensureStrmTabLoaded(normalized);
    }

    function activateStrmFragment(){
        const fragment=window.location?.hash?.slice(1)||'';
        const target=[failureLedgerCard,syncActions].find(card=>card?.id===fragment);
        const isDetail=fragment===runDetailCard.id;
        if(!isDetail){
            if(detailModal&&!document.getElementById('strmRunDetailModal').hidden)closeRunDetail(!target);
            if(window.location?.search?.includes('run_id=')){
                const url=new URL(window.location.href);
                url.searchParams.delete('run_id');
                window.history.replaceState(null,'',url);
            }
        }
        const tab=isDetail||target===syncActions?'schedule':target?'diagnostics':fragment;
        activateStrmTab(tab,{updateHash:false});
        if(isDetail){
            const id=new URLSearchParams(window.location.search).get('run_id');
            if(!detailModal?.isTop()||id!==selectedRunId)openRunDetail(id);
            return;
        }
        if(target)window.requestAnimationFrame(()=>{
            if(window.location.hash!==`#${fragment}`)return;
            target.focus({preventScroll:true});
            target.scrollIntoView({block:target===syncActions?'center':'start'});
        });
    }

    function ensureStrmTabLoaded(tab){
        if(tab!=='diagnostics'&&!configReady())return;
        if(strmLoadedTabs.has(tab)){
            if(tab==='schedule')void loadStatus();
            return;
        }
        strmLoadedTabs.add(tab);
        if(tab==='config'&&!strmBaseUrlInput.value.trim())void loadStrmBaseUrlCandidates();
        if(tab==='schedule'){void validateCron();void loadStatus();}
        if(tab==='diagnostics'){void loadIndexDiagnostics();void loadFailures();}
    }

    strmTabs.forEach((button,index)=>{
        button.addEventListener('click',()=>activateStrmTab(button.dataset.tab));
        button.addEventListener('keydown',event=>{
            let nextIndex=null;
            if(event.key==='ArrowRight')nextIndex=(index+1)%strmTabs.length;
            else if(event.key==='ArrowLeft')nextIndex=(index-1+strmTabs.length)%strmTabs.length;
            else if(event.key==='Home')nextIndex=0;
            else if(event.key==='End')nextIndex=strmTabs.length-1;
            if(nextIndex===null)return;
            event.preventDefault();
            activateStrmTab(strmTabs[nextIndex].dataset.tab,{focus:true});
        });
    });
    // Tag Input Helper System
    function initTagInput(boxEl, hiddenInputEl, options={}){
        const listEl=boxEl.querySelector('.strm-tag-list');
        const inputEl=boxEl.querySelector('.strm-tag-field');
        const badgeClass=options.badgeClass||'';
        let tags=[];

        function syncHidden(){
            hiddenInputEl.value=tags.join(',');
            if(typeof options.onChange === 'function') options.onChange(tags);
        }
        function renderTags(){
            listEl.innerHTML='';
            tags.forEach((tag,idx)=>{
                const badge=document.createElement('span');
                badge.className='tag-chip-badge'+(badgeClass?' '+badgeClass:'');
                badge.textContent=tag+' ';
                const btn=document.createElement('button');
                btn.type='button';
                btn.className='tag-chip-remove';
                btn.setAttribute('aria-label',`删除 ${tag}`);
                btn.innerHTML='&times;';
                btn.addEventListener('click',e=>{
                    e.stopPropagation();
                    removeTag(idx);
                });
                badge.appendChild(btn);
                listEl.appendChild(badge);
            });
            syncHidden();
        }
        function addTags(rawText){
            if(!rawText)return;
            const items=String(rawText).split(/[,，\r\n\s]+/).map(s=>s.trim().toLowerCase().replace(/^\./,'')).filter(Boolean);
            let added=false;
            items.forEach(item=>{
                if(item && !tags.includes(item)){
                    tags.push(item);
                    added=true;
                }
            });
            if(added) renderTags();
        }
        function removeTag(index){
            if(index>=0 && index<tags.length){
                tags.splice(index,1);
                renderTags();
            }
        }
        function setTagsFromString(rawText){
            tags=(rawText||'').split(/[,，\r\n\s]+/).map(s=>s.trim().toLowerCase().replace(/^\./,'')).filter(Boolean);
            renderTags();
        }

        boxEl.addEventListener('click',e=>{
            if(!e.target.closest('.tag-chip-remove')) inputEl.focus();
        });
        inputEl.addEventListener('keydown',e=>{
            if(e.key==='Enter'||e.key===','||e.key==='，'){
                e.preventDefault();
                addTags(inputEl.value);
                inputEl.value='';
            }else if(e.key==='Backspace'&&!inputEl.value&&tags.length>0){
                removeTag(tags.length-1);
            }
        });
        inputEl.addEventListener('blur',()=>{
            if(inputEl.value.trim()){
                addTags(inputEl.value);
                inputEl.value='';
            }
        });

        return { addTags, removeTag, setTagsFromString, getTags:()=>[...tags] };
    }

    const videoTagInput = initTagInput(videoExtsBox, videoExtsInput);
    const metadataTagInput = initTagInput(metadataExtsBox, metadataExtsInput);

    function syncSourceReservation(list){
        requestAnimationFrame(()=>{
            if(!list)return;
            const listRect=list.getBoundingClientRect();
            const styles=getComputedStyle(list);
            const paddingBottom=Number.parseFloat(styles.paddingBottom)||0;
            const contentBottom=[...list.children].reduce((max,child)=>Math.max(max,child.getBoundingClientRect().bottom-listRect.top),0);
            const height=Math.min(720,Math.max(46,Math.ceil(contentBottom+paddingBottom)));
            document.documentElement?.style?.setProperty('--strm-source-reserved-height',`${height}px`);
            try{
                sessionStorage.setItem('mediaflux:strm-source-height',String(height));
                sessionStorage.setItem('mediaflux:strm-source-rows',String(Math.min(12,Math.max(1,sources.length))));
            }catch(_) {}
        });
    }
    function renderSources(){
        input.value=JSON.stringify(sources);
        const list=document.getElementById('strmSourceList');
        list.setAttribute('aria-busy','false');
        if(!sources.length){
            list.innerHTML='<div class="strm-source-empty"><i data-lucide="folder-plus"></i><span>暂未设置网盘扫描目录，请点击右上角选择</span></div>';
            window.renderLucideIcons?.(list);
            syncSourceReservation(list);
            return;
        }
        list.innerHTML=sources.map((source,index)=>`
            <div class="strm-source-chip">
                <i data-lucide="folder" class="strm-source-chip-icon"></i>
                <span class="strm-source-chip-text">${source.name ? `${esc(source.name)} (ID: ${esc(source.id)})` : `ID: ${esc(source.id)}`}</span>
                <button type="button" class="strm-source-chip-remove" data-remove-source="${index}" title="移除目录" aria-label="移除目录">&times;</button>
            </div>
        `).join('');
        window.renderLucideIcons?.(list);
        syncSourceReservation(list);
        list.querySelectorAll('[data-remove-source]').forEach(btn=>btn.addEventListener('click',()=>{
            sources.splice(Number(btn.dataset.removeSource),1);
            renderSources();
        }));
    }

    const normalizeBaseUrl=value=>String(value??'').trim().replace(/\/+$/,'');
    const isBaseUrlManaged=()=>strmBaseUrlInput.dataset.managedByEnvironment==='true';
    function setBaseUrlRefreshState(state,message=''){
        const copy={
            idle:['现有 STRM 链接','播放地址变更并保存后，需要完整校准才能统一更新已有 STRM。'],
            pending:['等待完整刷新','新播放地址已保存；完整校准后，已有 STRM 才会统一改用该地址。'],
            running:['正在完整刷新','完整校准已启动，可在“自动调度与运行”中查看实时进度。'],
            current:['链接地址已校准','最近一次完整校准已使用当前播放服务地址。'],
            error:['完整刷新未完成','上次完整校准未完全成功，请查看运行记录后重试。'],
        }[state]||['现有 STRM 链接','播放地址变更并保存后，需要完整校准才能统一更新已有 STRM。'];
        strmBaseUrlRefresh.dataset.state=state;
        strmBaseUrlRefresh.hidden=state==='idle';
        strmBaseUrlRefreshTitle.textContent=copy[0];
        strmBaseUrlRefreshText.textContent=message||copy[1];
        const actionable=(state==='pending'||state==='error')&&configReady()&&!strmSyncRunning&&!isBaseUrlManaged();
        refreshStrmBaseUrlBtn.disabled=!actionable;
        refreshStrmBaseUrlBtn.setAttribute('aria-disabled',String(!actionable));
    }
    function syncBaseUrlControlAvailability(){
        const managed=isBaseUrlManaged();
        const hasCandidates=strmBaseUrlCandidates.dataset.hasCandidates==='true';
        strmBaseUrlDetectBtn.disabled=!configReady()||managed;
        strmBaseUrlCandidates.disabled=!configReady()||managed||!hasCandidates;
        if(managed){
            strmBaseUrlState.dataset.tone='warning';
            strmBaseUrlState.textContent='播放地址由部署环境管理，请修改环境变量后重启服务。';
        }
        setBaseUrlRefreshState(strmBaseUrlRefresh.dataset.state||'idle');
    }
    function syncBaseUrlRefreshFromStatus(status){
        const last=status.last_run&&typeof status.last_run==='object'?status.last_run:{};
        const result=last.result&&typeof last.result==='object'?last.result:{};
        const lastRunId=Math.max(0,Number(last.id||0));
        const lastMode=String(result.mode||'');
        const lastBaseUrl=normalizeBaseUrl(result.base_url||'');
        const currentBaseUrl=normalizeBaseUrl(strmBaseUrlInput.dataset.configInitialValue||strmBaseUrlInput.value);
        lastKnownStrmRunId=lastRunId;
        strmSyncRunning=!!status.running;
        if(baseUrlRefreshAwaitingRun){
            if(status.running){setBaseUrlRefreshState('running');return;}
            if(lastRunId&&lastRunId!==baseUrlRefreshBaselineRunId){
                baseUrlRefreshAwaitingRun=false;
                if(last.status==='success'&&(lastMode==='full'||lastMode==='full_fallback')&&lastBaseUrl===currentBaseUrl){
                    baseUrlRefreshPending=false;
                    setBaseUrlRefreshState('current');
                }else{
                    baseUrlRefreshPending=true;
                    setBaseUrlRefreshState('error');
                }
                return;
            }
        }
        if(last.status==='success'&&(lastMode==='full'||lastMode==='full_fallback')&&lastBaseUrl&&currentBaseUrl){
            baseUrlRefreshPending=lastBaseUrl!==currentBaseUrl;
            setBaseUrlRefreshState(baseUrlRefreshPending?'pending':'current');
            return;
        }
        setBaseUrlRefreshState(baseUrlRefreshPending?'pending':'idle');
    }

    const strmAddressWarningText={
        lan_binding_disabled:'当前服务仅监听本机；如需局域网播放，请先在控制台设置中允许专用网络访问。',
        container_address_unreliable:'容器内无法可靠识别宿主机地址，请优先使用当前访问地址、宿主机 IP 或反向代理域名。',
        no_lan_address:'没有检测到可用的局域网 IPv4，请手动填写宿主机地址。',
        multiple_lan_addresses:'检测到多个网卡地址，请选择媒体服务器所在网络能够访问的一项。',
    };
    function browserBaseUrlCandidate(){
        if(!['http:','https:'].includes(window.location.protocol))return null;
        return {url:window.location.origin,source:'browser_origin',label:'当前访问地址'};
    }
    function renderStrmBaseUrlCandidates(payload, interactive=false){
        const rows=[];
        const configured=String(payload.configured||'').replace(/\/$/,'');
        if(configured)rows.push({url:configured,source:'configured',label:'已保存地址'});
        const browser=browserBaseUrlCandidate();
        if(browser)rows.push(browser);
        (payload.candidates||[]).forEach(item=>rows.push(item));
        const unique=[];const seen=new Set();
        rows.forEach(item=>{const url=String(item.url||'').replace(/\/$/,'');if(url&&!seen.has(url)){seen.add(url);unique.push({...item,url});}});
        strmBaseUrlCandidates.replaceChildren();
        const placeholder=document.createElement('option');
        placeholder.value='';
        placeholder.textContent=unique.length?'选择发现的候选地址':'未发现候选地址';
        strmBaseUrlCandidates.appendChild(placeholder);
        unique.forEach(item=>{const option=document.createElement('option');option.value=item.url;option.textContent=`${item.label||'候选地址'} · ${item.url}`;strmBaseUrlCandidates.appendChild(option);});
        strmBaseUrlCandidates.dataset.hasCandidates=unique.length?'true':'false';
        syncBaseUrlControlAvailability();
        const warnings=(payload.warnings||[]).map(code=>strmAddressWarningText[code]).filter(Boolean);
        if(browser&&['localhost','127.0.0.1','0.0.0.0'].includes(window.location.hostname)){warnings.unshift('当前浏览器地址仅适合本机访问，其他设备请不要选择 localhost。');}
        strmBaseUrlState.dataset.tone=warnings.length?'warning':'success';
        strmBaseUrlState.textContent=warnings[0]||(unique.length?`已发现 ${unique.length} 个候选地址；请选择媒体服务器实际可达的一项。`:'未发现候选地址，请手动填写媒体服务器可访问的地址。');

        if(interactive){
            if(unique.length){
                const best=unique.find(item=>!item.url.includes('127.0.0.1')&&!item.url.includes('localhost')&&!item.url.includes('0.0.0.0'))||unique[0];
                if(best){
                    strmBaseUrlInput.value=best.url;
                    strmBaseUrlInput.dispatchEvent(new Event('input',{bubbles:true}));
                    if(unique.length>1){
                        strmBaseUrlCandidates.value=best.url;
                        strmBaseUrlCandidates.style.display='block';
                    }else{
                        strmBaseUrlCandidates.style.display='none';
                    }
                    if(window.showToast)window.showToast(`已自动探测到局域网地址: ${best.url}`,'success');
                }
            }else{
                if(window.showToast)window.showToast('未探测到可用局域网地址，请手动输入','warning');
            }
        }
    }
    async function loadStrmBaseUrlCandidates(interactive=false){
        if(strmBaseUrlDetectBtn.disabled||!configReady()||isBaseUrlManaged())return;
        strmBaseUrlDetectBtn.disabled=true;strmBaseUrlDetectBtn.classList.add('is-loading');strmBaseUrlDetectBtn.setAttribute('aria-busy','true');
        strmBaseUrlState.dataset.tone='testing';strmBaseUrlState.textContent='正在发现监听配置与局域网候选地址…';
        try{const response=await fetch('/api/strm/base-url-candidates');const data=await response.json();if(!response.ok)throw new Error(data.error||'候选地址读取失败');renderStrmBaseUrlCandidates(data, interactive);}
        catch(error){
            strmBaseUrlState.dataset.tone='error';strmBaseUrlState.textContent=error.message||'候选地址读取失败，请手动填写。';
            if(interactive&&window.showToast)window.showToast(error.message||'候选地址探测失败','error');
        }
        finally{strmBaseUrlDetectBtn.classList.remove('is-loading');strmBaseUrlDetectBtn.setAttribute('aria-busy','false');syncBaseUrlControlAvailability();}
    }

    function syncMetadata(){
        const enabled = metadata.checked;
        const metadataRow = document.getElementById('strmMetadataExtRow');
        if (metadataRow) {
            metadataRow.classList.toggle('is-disabled', !enabled);
            metadataRow.style.display = enabled ? '' : 'none';
        }
        metadataExtsBox.classList.toggle('is-disabled', !enabled);
        const extField = document.getElementById('strmMetadataExtField');
        if (extField) extField.disabled = !enabled;
    }

    function setTag(text,tone,message=''){
        const tag=document.getElementById('strmStateTag');
        tag.textContent=text;
        tag.dataset.tone=tone;
        const notice=document.getElementById('strmNextRun');
        notice.textContent=message;
        notice.hidden=!message;
    }
    function renderStatus(s){
        const metadataQueue=s.metadata_queue&&typeof s.metadata_queue==='object'?s.metadata_queue:{};
        const metadataPending=Math.max(0,Number(metadataQueue.pending||0));
        const metadataFailed=Math.max(0,Number(metadataQueue.failed||0));
        const metadataPaused=!s.running&&metadataPending>0&&metadataQueue.enabled===false;
        const metadataRunning=Math.max(0,Number(metadataQueue.running||0));
        const metadataActive=!s.running&&metadataRunning>0;
        const metadataWaiting=!s.running&&metadataPending>0&&!metadataPaused&&!metadataActive;
        metadataCancellable=Math.max(0,Number(metadataQueue.cancellable||0));
        const queueSummary=document.getElementById('strmMetadataQueueSummary');
        if(queueSummary)queueSummary.textContent=`伴随待办 ${Math.max(0,metadataPending-metadataRunning).toLocaleString()} 项 · 处理中 ${metadataRunning.toLocaleString()} 项`;
        if(cancelMetadataBtn)cancelMetadataBtn.disabled=metadataCancelBusy||metadataCancellable===0;
        setTag(s.running?'同步中':metadataActive?'元数据处理中':metadataWaiting?'元数据等待处理'
            :metadataPaused?'元数据已暂停':metadataFailed>0?'元数据有失败':s.config_error?'配置不完整'
            :s.enabled?'定时已启用':'定时已停用',
            s.running||metadataActive?'active':metadataPaused||metadataFailed>0||s.config_error?'warning':s.enabled?'success':'',
            s.config_error||'');
        document.getElementById('strmStateTag').title=s.next_run?`下次调度 ${s.next_run}`:'';
        syncHistory(s);
        const last=s.last_run||{};
        document.getElementById('strmLastRun').textContent=last.started_at?`${last.started_at}`:'暂无运行记录';
        const lastStats=last.result&&last.result.stats&&typeof last.result.stats==='object'?last.result.stats:{};
        const lastMode=String(last.result?.mode||'');
        const metricNode=document.getElementById('strmLastRunMetrics');
        if(lastMode==='fast_noop')metricNode.textContent='本次增量检查没有待处理的整理变化';
        else metricNode.textContent=[
            [lastStats.directories,'个目录'],[lastStats.directory_requests,'次请求'],
            [lastStats.scan_workers_peak,'峰值线程'],[lastStats.scan_elapsed_seconds,'秒'],
        ].filter(([value])=>Number.isFinite(value)).map(([value,label])=>
            label==='峰值线程'?`峰值 ${value} 线程`:`${value.toLocaleString('zh-CN',{maximumFractionDigits:1})} ${label}`
        ).join(' · ');
        const progress=s.progress||{};
        const completed=Math.max(0,Number(progress.completed||0));
        const total=Math.max(0,Number(progress.total||0));
        const percent=Math.max(0,Math.min(100,Number(progress.percent||0)));
        const stage=progress.stage||'idle';
        const scanWithoutTotal=!!s.running&&stage==='scan'&&total<=1;
        const scanPages=progress.scan_pages;
        const progressStage=document.getElementById('strmProgressStage');
        progressStage.textContent=metadataActive?(metadataQueue.enabled===false?'伴随同步已关闭 · 当前任务收尾中':'STRM 已完成 · 元数据后台处理中'):metadataPaused?'伴随元数据同步已关闭 · 队列暂停':metadataWaiting?(Number(metadataQueue.breaker_seconds||0)>0?'元数据队列等待重试（临时退避）':metadataQueue.consumer_active===false?'元数据队列等待消费者':'元数据队列等待后台领取'):String(progress.detail||(stage!=='idle'?stage:s.running?'正在准备同步':'等待任务'));
        lastStatusProgressText=progressStage.textContent;
        const showingMetadataQueue=metadataActive||metadataPaused||metadataWaiting;
        const progressCount=document.getElementById('strmProgressCount');
        if(showingMetadataQueue){
            progressCount.textContent=`队列 ${metadataPending} 项${Number(metadataQueue.retry_wait||0)>0?` · ${Number(metadataQueue.retry_wait)} 项等待重试`:''}`;
        }else if(scanWithoutTotal){
            progressCount.textContent=Number.isSafeInteger(scanPages)&&scanPages>=0?`已读 ${scanPages.toLocaleString()} 页`:'正在读取';
        }else{
            progressCount.textContent=stage==='idle'?'—':`${completed} / ${total} · ${percent}%`;
        }
        document.getElementById('strmProgressBar').style.transform=`scaleX(${showingMetadataQueue?1:scanWithoutTotal?0:percent/100})`;
        const dot=document.getElementById('strmStatusDot');
        if(dot)dot.className='status-dot'+(s.running||metadataActive?' active':'');
        const runtime=Array.isArray(s.source_runtime)?s.source_runtime:[];
        const sourceRuntime=document.getElementById('strmSourceRuntime');
        sourceRuntime.innerHTML=runtime.map(row=>`<div><strong>${esc(row.name||'光鸭来源')}</strong> · ${runStates.get(row.status)||'等待中'} · ${Number(row.completed||0)}/${Number(row.total||0)}</div>`).join('');
        runStrmFullBtn.disabled=!!s.running;
        if(runStrmFullBtn.dataset.running!==String(!!s.running)){
            runStrmFullBtn.dataset.running=String(!!s.running);
            runStrmFullBtn.innerHTML=s.running?'<i data-lucide="loader-2" class="spin"></i>校准中…':'<i data-lucide="scan-search"></i>完整校准';
            window.renderLucideIcons?.(runStrmFullBtn);
        }
        syncBaseUrlRefreshFromStatus(s);
        statusShouldPoll=!!s.running||(metadataPending>0&&metadataQueue.enabled!==false);
        statusShouldPoll=statusShouldPoll||metadataRunning>0;
        if(!statusShouldPoll)clearStatusPoll();
    }
    async function cancelMetadataBacklog(event){
        if(metadataCancelBusy||metadataCancellable===0)return;
        metadataCancelBusy=true;
        cancelMetadataBtn.disabled=true;
        cancelMetadataBtn.setAttribute('aria-busy','true');
        try{
            const previewResponse=await fetch('/api/strm/metadata/cancel-pending/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
            const prepared=await previewResponse.json();
            if(!previewResponse.ok||prepared.ok===false)throw new Error(prepared.error||'队列预览失败');
            const count=Number(prepared.preview?.count||0);
            const confirmed=await appConfirm({trigger:event.currentTarget,title:'取消伴随元数据待办',message:`将取消本次预览中的 ${count.toLocaleString()} 项未安装下载任务，保留取消记录和已落盘任务的刷新交接。不启动同步、不改变同步开关、不删除任何已落盘文件。正在处理和之后新增的任务不受影响。`,confirmText:'确认清除待办',danger:true});
            if(!confirmed)return;
            const response=await fetch('/api/strm/metadata/cancel-pending',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmation_token:prepared.confirmation_token,confirm:true})});
            const data=await response.json();
            if(!response.ok||data.ok===false)throw new Error(data.error||'取消队列失败');
            window.showToast?.(data.summary||`已取消 ${Number(data.cancelled||0)} 项待办`,'success');
        }catch(error){
            window.showToast?.(error.message||'取消队列失败','error');
        }finally{
            await loadStatus({background:true});
            metadataCancelBusy=false;
            cancelMetadataBtn.disabled=metadataCancellable===0;
            cancelMetadataBtn.setAttribute('aria-busy','false');
        }
    }
    cancelMetadataBtn?.addEventListener('click',cancelMetadataBacklog);
    function clearStatusPoll(){
        if(pollTimer!==null)window.clearTimeout(pollTimer);
        pollTimer=null;
    }
    function stopStatusPolling({abort=false}={}){
        clearStatusPoll();
        if(abort&&statusAbortController){
            statusAbortController.abort();
            statusAbortController=null;
        }
    }
    function canPollStatus(){return activeStrmTab==='schedule'&&!document.hidden&&statusShouldPoll;}
    function scheduleStatusPoll(delay=STRM_STATUS_POLL_MS){
        clearStatusPoll();
        if(!canPollStatus())return;
        pollTimer=window.setTimeout(pollStatus,delay);
    }
    function renderStatusSyncError(){
        const progressStage=document.getElementById('strmProgressStage');
        if(!progressStage)return;
        const stable=lastStatusProgressText||progressStage.textContent||'尚未取得同步状态';
        if(!lastStatusProgressText)lastStatusProgressText=stable;
        progressStage.textContent=`${stable} · 状态同步失败，重试中`;
    }
    async function loadStatus({background=false}={}){
        const serial=++statusRequestSerial;
        statusAbortController?.abort();
        const controller=new AbortController();
        statusAbortController=controller;
        try{
            const response=await fetch('/api/strm/schedule',{signal:controller.signal});
            if(!response.ok)throw new Error(`状态接口返回 ${response.status||'非 2xx'}`);
            const data=await response.json();
            if(!data||typeof data!=='object'||Array.isArray(data))throw new Error('状态接口响应无效');
            if(controller.signal.aborted||serial!==statusRequestSerial)return {ok:true,stale:true};
            renderStatus(data);
            scheduleStatusPoll();
            return {ok:true,data};
        }catch(error){
            if(controller.signal.aborted||error?.name==='AbortError'||serial!==statusRequestSerial)return {ok:false,stale:true,error};
            if(background&&lastStatusProgressText)renderStatusSyncError();
            else{
                setTag('状态读取失败','warning','暂时无法读取同步状态，请刷新重试。');
            }
            return {ok:false,error};
        }finally{
            if(serial===statusRequestSerial)statusAbortController=null;
        }
    }
    async function pollStatus(){
        pollTimer=null;
        const result=await loadStatus({background:true});
        if(!result.ok&&!result.stale)scheduleStatusPoll(STRM_STATUS_RETRY_MS);
    }
    document.addEventListener?.('visibilitychange',()=>{
        if(document.hidden)stopStatusPolling({abort:true});
        else if(activeStrmTab==='schedule'&&configReady())void loadStatus({background:true});
    });

    const runStates=new Map([
        ['partial','部分完成'], ['partial_failed','部分完成'], ['failed','同步异常'],
        ['error','同步异常'], ['revert_failed','同步异常'], ['skipped','已中止'],
        ['stopped','已中止'], ['interrupted','已中止'], ['cancelled','已中止'],
        ['success','已完成'], ['completed','已完成'], ['running','同步中'], ['started','同步中'], ['queued','等待中'],
    ]);
    const runTriggers=new Map([
        ['manual','手动'], ['cron','定时'], ['organize','整理联动'], ['telegram','Telegram'], ['config-retirement','来源配置变更'],
    ]);
    const runReasons=new Map([
        ['scan_total_changed','光鸭目录分页总数发生变化，读取不完整。'],
        ['scan_total_missing','光鸭未返回有效的目录总数，无法确认是否已读完。'],
        ['scan_incomplete','光鸭目录扫描不完整。'],
        ['scan_entry_limit','光鸭目录条目超过本次扫描上限。'],
        ['scan_timeout','光鸭目录扫描超过本次运行时限。'],
        ['round_cleanup_skipped','整轮扫描未完整或存在异常，已跳过删除型清理、来源退役与空目录清理。'],
        ['media_refresh_pending','媒体库刷新仍在等待后台处理。'],
    ]);

    const runModes=new Map([
        ['full','完整校准'], ['full_fallback','转完整校准'], ['fast','增量同步'],
        ['incremental','增量同步'], ['fast_partial','部分增量'], ['fast_noop','增量检查'],
    ]);
    function runTone(status){
        switch(status){
            case 'success':case 'completed':return 'success';
            case 'running':case 'started':case 'queued':return 'active';
            case 'error':case 'failed':case 'revert_failed':return 'error';
            default:return runStates.has(status)?'warning':'';
        }
    }
    function runTime(stamp){
        return typeof stamp==='string'&&/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d/.test(stamp)
            ?stamp.slice(0,19).replace('T',' '):'—';
    }
    function runElapsed(seconds){
        if(!Number.isFinite(seconds)||seconds<0)return '—';
        if(seconds<60)return seconds.toLocaleString('zh-CN',{maximumFractionDigits:2})+' 秒';
        const total=Math.floor(seconds);
        const hours=Math.floor(total/3600);
        const minutes=Math.floor(total%3600/60);
        return hours?`${hours} 时 ${minutes} 分`:`${minutes} 分 ${total%60} 秒`;
    }
    function runChanges(run){
        if(run.mode==='fast_noop')return '无待同步变化';
        const stats=run.stats||{};
        const lines=[];
        for(const [key,label] of [['failed','失败'],['created','新建'],['updated','更新'],['cleaned','清理']]){
            if(stats[key]>0)lines.push(label+' '+stats[key].toLocaleString());
        }
        if(lines.length)return lines.join(' · ');
        if(stats.generated>0)return '生成 '+stats.generated.toLocaleString();
        return stats.created===0&&stats.updated===0?'无新增或更新':'—';
    }
    function renderHistory(rows){
        const focusIndex=[...historyList.children].indexOf(document.activeElement);
        if(!rows.length){
            historyList.innerHTML='<p class="strm-history-empty">暂无运行记录</p>';
            if(focusIndex>=0)historyMore.querySelector('summary').focus({preventScroll:true});
            return;
        }
        // 同一次运行只更新变化的单元格内容，保留键盘焦点和弹窗返回位置。
        const previous=new Map([...historyList.querySelectorAll('[data-run-id]')].map(node=>[node.dataset.runId,node]));
        const buttons=rows.map(run=>{
            const id=String(run.run_id);
            const button=previous.get(id)||document.createElement('button');
            const changes=runChanges(run);
            const cells=`<span class="strm-run-id">#${id}</span><time>${runTime(run.started_at)}</time>
                <span class="strm-run-trigger">${runTriggers.get(run.trigger_type)||'未知'}</span>
                <span class="strm-run-mode">${runModes.get(run.mode)||'—'}</span>
                <span class="strm-run-elapsed">${runElapsed(run.elapsed_seconds)}</span>
                <span class="strm-run-changes" title="${esc(changes)}">${esc(changes)}</span>
                <span class="strm-run-state" data-tone="${runTone(run.status)}">${runStates.get(run.status)||'状态未知'}</span>
                <i data-lucide="chevron-right"></i>`;
            if(button.dataset.runId!==id){
                button.type='button';
                button.className='strm-history-row';
                button.dataset.runId=id;
                button.setAttribute('aria-haspopup','dialog');
                button.addEventListener('click',()=>{
                    const url=new URL(window.location.href);
                    url.searchParams.set('run_id',id);
                    url.hash=runDetailCard.id;
                    window.history.pushState({strmFromHistory:true},'',url);
                    openRunDetail(id,button);
                });
            }
            if(button._cells!==cells){
                button.innerHTML=cells;
                button._cells=cells;
                window.renderLucideIcons?.(button);
            }
            previous.delete(id);
            return button;
        });
        for(const node of previous.values())node.remove();
        historyList.querySelector('p')?.remove();
        buttons.forEach((button,index)=>{
            const at=historyList.children[index];
            if(at!==button)historyList.insertBefore(button,at||null);
        });
        if(focusIndex>=0&&!historyList.contains(document.activeElement)){
            buttons[Math.min(focusIndex,buttons.length-1)].focus({preventScroll:true});
        }
    }

    async function loadHistory(page=historyPage){
        const ticket=historyGate.begin();
        historyClear=null;
        clearHistoryBtn.disabled=true;
        historyList.setAttribute('aria-busy','true');
        historyRefresh.setAttribute('aria-busy','true');
        historyPrev.disabled=historyNext.disabled=historyRefresh.disabled=true;
        try{
            const offset=(page-1)*HISTORY_PAGE_SIZE;
            const response=await fetch(`/api/strm/runs?limit=${HISTORY_PAGE_SIZE}&offset=${offset}`,{signal:ticket.signal});
            if(!response.ok)throw new Error();
            const data=await response.json();
            if(!historyGate.isCurrent(ticket))return;
            if(!Array.isArray(data?.items)||!Number.isSafeInteger(data.total)||data.total<0||
                !data.items.every(row=>Number.isSafeInteger(row?.run_id)&&row.run_id>0))throw new Error();
            const pages=Math.max(1,Math.ceil(data.total/HISTORY_PAGE_SIZE));
            if(page>pages)return loadHistory(pages);
            historyPages=pages;
            historyPage=page;
            document.getElementById('strmHistoryTotal').textContent=`共 ${data.total.toLocaleString()} 次`;
            document.getElementById('strmHistoryPage').textContent=`${page} / ${pages}`;
            renderHistory(data.items);
            if(Number.isSafeInteger(data.clearable_count)&&data.clearable_count>0&&data.clear_snapshot){
                historyClear={count:data.clearable_count,snapshot:data.clear_snapshot};
            }
        }catch(_){
            if(!historyGate.isCurrent(ticket))return;
            if(historyList.querySelector('button'))window.showToast?.('运行历史刷新失败，已保留原记录','error');
            else historyList.innerHTML='<p class="strm-history-empty">运行历史暂不可用，请稍后刷新。</p>';
        }finally{
            if(historyGate.finish(ticket)){
                historyList.setAttribute('aria-busy','false');
                historyRefresh.setAttribute('aria-busy','false');
                historyRefresh.disabled=false;
                historyPrev.disabled=historyPage<=1;
                historyNext.disabled=historyPage>=historyPages;
                clearHistoryBtn.disabled=!historyClear;
                document.getElementById('strmHistoryScope').textContent=historyClear
                    ?`全部页面 · 已结束 ${historyClear.count.toLocaleString()} 条`:'暂无可清除的记录';
            }
        }
    }
    historyPrev.addEventListener('click',()=>loadHistory(historyPage-1));
    historyNext.addEventListener('click',()=>loadHistory(historyPage+1));
    historyRefresh.addEventListener('click',()=>loadHistory());
    historyMore.addEventListener('toggle',()=>{
        if(!historyMore.open)return;
        const menu=historyMore.querySelector('.strm-history-menu');
        const bounds=historyMore.getBoundingClientRect();
        const bottom=document.querySelector('.strm-settings-savebar')?.getBoundingClientRect().top||window.innerHeight;
        const space=menu.offsetHeight+8;
        menu.classList.toggle('opens-up',bottom-bounds.bottom<space&&bounds.top>=space);
    });
    historyMore.addEventListener('keydown',event=>{
        if(event.key!=='Escape'||!historyMore.open)return;
        historyMore.open=false;
        historyMore.querySelector('summary').focus();
    });
    for(const event of ['click','focusin'])document.addEventListener?.(event,e=>{
        if(historyMore.open&&!historyMore.contains(e.target))historyMore.open=false;
    });

    async function clearHistory({all=false,run}){
        const selection=historyClear;
        if(all ? !selection : !run?.clearable)return;
        historyMore.open=false;
        const origin=window.location.href;
        const sameView=()=>activeStrmTab==='schedule'&&window.location.href===origin&&(all||selectedRun?.run_id===run.run_id);
        const scope=all?`所有页面中已结束的 ${selection.count.toLocaleString()} 条记录`:`运行 #${run.run_id}`;
        const body=all?{all:true,snapshot:selection.snapshot}:{run_id:run.run_id};
        const result=await appConfirm({
            trigger:all?historyMore.querySelector('summary'):clearRunBtn,
            title:all?'清空运行历史？':'清除运行记录？',
            message:`将从本实例的运行历史列表移除${scope}。正在运行的任务、看板状态和失败台账都会保留，云盘和本地文件不受影响。`,
            confirmText:all?'确认清空':'确认清除',
            loadingText:'清除中…',
            danger:true,
            async onConfirm(){
                if(!sameView()){
                    window.showToast('页面已切换，未清除运行记录。','warning');
                    return false;
                }
                const response=await fetch('/api/strm/runs/clear',{
                    method:'POST',headers:{'Content-Type':'application/json'},
                    body:JSON.stringify({...body,confirm:true}),
                });
                if([404,409].includes(response.status))return {stale:true};
                if(!response.ok)throw new Error('清除失败，请稍后重试。');
                return response.json();
            },
        });
        if(!result)return;
        if(result.stale){
            window.showToast('清除范围已变化或已过期，请重新确认。','warning');
            if(detailModal?.isTop())void loadRunDetail();
        }else{
            window.showToast(`已从运行历史移除 ${result.cleared.toLocaleString()} 条记录`,'success');
            if(sameView()){
                selectedRun=null;
                if(!all&&detailModal?.isTop())detailModal.requestClose();
            }
        }
        if(activeStrmTab==='schedule')await loadHistory(all?1:historyPage);
    }
    clearHistoryBtn.addEventListener('click',()=>clearHistory({all:true}));
    clearRunBtn.addEventListener('click',()=>clearHistory({run:selectedRun}));

    function syncHistory(status){
        if(activeStrmTab!=='schedule')return;
        // 只在任务切换或结算时更新历史，实时进度轮询不重复读历史。
        const stamp=[status.last_run?.id,status.last_run?.status,status.running].join(':');
        if(historyStamp&&historyStamp!==stamp){
            void loadHistory();
            if(detailModal?.isTop()&&(!selectedRun||runTone(selectedRun.status)==='active'
                ||selectedRun.reasons?.includes('media_refresh_pending')))void loadRunDetail();
        }
        historyStamp=stamp;
    }

    function setRunReasonLines(lines){
        runDetailReasons.replaceChildren(...lines.map(text=>{
            const item=document.createElement('li');
            item.textContent=text;
            return item;
        }));
    }
    function renderRunDetail(run={},message=''){
        const tone=runTone(run.status);
        const empty=message!==''&&(message!=='读取中'||!run.run_id);
        runDetailContent.classList.toggle('is-empty',empty);
        runDetailStatus.textContent=message||(runStates.get(run.status)||'状态未知');
        runDetailStatus.dataset.tone=tone;
        runDetailContent.dataset.tone=tone;
        runDetailId.textContent=run.run_id?`#${run.run_id}`:'';
        clearRunBtn.hidden=run.clearable!==true;
        document.getElementById('strmRunHidden').hidden=run.hidden!==true;
        const trigger=runTriggers.get(run.trigger_type);
        const mode=runModes.get(run.mode);
        document.getElementById('strmRunDetailTrigger').textContent=[trigger,mode].filter(Boolean).join(' · ');
        document.getElementById('strmRunDetailElapsed').textContent=run.elapsed_seconds==null?'':'耗时 '+runElapsed(run.elapsed_seconds);
        document.getElementById('strmRunDetailStart').textContent=runTime(run.started_at);
        document.getElementById('strmRunDetailTime').textContent=runTime(run.finished_at);
        for(const value of runDetailContent.querySelectorAll('[data-strm-stat]')){
            const count=run.stats?.[value.dataset.strmStat];
            value.textContent=Number.isSafeInteger(count)&&count>=0?count.toLocaleString():'—';
        }

        const codes=new Set(Array.isArray(run.reasons)?run.reasons:[]);
        const sourceCodes=new Set();
        const lines=[];
        for(const source of Array.isArray(run.sources)?run.sources:[]){
            const reason=runReasons.get(source?.reason);
            if(!reason)continue;
            sourceCodes.add(source.reason);
            const name=typeof source.name==='string'?source.name.trim().slice(0,80):'';
            lines.push(name?`「${name}」${reason}`:reason);
        }
        for(const code of codes){
            if(!sourceCodes.has(code)&&runReasons.has(code))lines.push(runReasons.get(code));
        }
        const abnormal=tone==='warning'||tone==='error';
        const pageIssue=['scan_total_changed','scan_total_missing'].some(code=>codes.has(code)||sourceCodes.has(code));
        const refreshPending=codes.has('media_refresh_pending')&&!pageIssue;
        if(!lines.length){
            if(message==='读取中')lines.push('正在读取运行详情…');
            else if(message==='读取失败')lines.push('运行详情暂不可用，请点击「刷新详情」重读。');
            else if(message)lines.push(selectedRunId===null?'首次同步后，可在这里查看扫描、生成和清理结果。':'未找到这次 STRM 同步运行，请在运行历史中核对编号。');
            else if(abnormal)lines.push('这次运行的记录未提供具体异常原因。');
            else if(tone==='active')lines.push('任务尚未结束，可在运行状态中查看实时进度。');
            else if(tone==='success')lines.push('本次同步已完成。');
            else lines.push('这次运行没有可用的状态信息。');
        }
        setRunReasonLines(lines);
        runDetailNext.textContent=pageIssue?'请稍后再执行完整校准，无需改动云盘文件。'
            :refreshPending?'请等待后台刷新，稍后查看媒体库状态。'
            :abnormal?'请核对同步来源和配置，确认后可执行完整校准。':'';
        runDetailSchedule.hidden=refreshPending||!(abnormal||pageIssue);
        runDetailClose.hidden=!runDetailSchedule.hidden;
    }

    async function loadRunDetail(){
        const ticket=detailGate.begin();
        const id=selectedRunId;
        const fromRefresh=document.activeElement===runDetailRefreshBtn;
        const valid=id===null||/^[1-9]\d{0,18}$/.test(id);
        const query=id===null?'':`?run_id=${id}`;
        runDetailRefreshBtn.disabled=true;
        clearRunBtn.disabled=true;
        runDetailRefreshBtn.setAttribute('aria-busy','true');
        runDetailContent.setAttribute('aria-busy','true');
        if(!selectedRun)renderRunDetail({run_id:valid?id:null},'读取中');
        try{
            const response=valid?await fetch(`/api/strm/run-detail${query}`,{signal:ticket.signal}):null;
            if(response&&!response.ok&&![400,404].includes(response.status))throw new Error();
            const run=response?.ok?await response.json():null;
            if(!detailGate.isCurrent(ticket))return;
            if(!run){
                selectedRun=null;
                renderRunDetail({run_id:valid?id:null},id===null?'暂无记录':'未找到运行');
            }else{
                if(!Number.isSafeInteger(run.run_id)||run.run_id<1||(id!==null&&String(run.run_id)!==id))throw new Error();
                selectedRun=run;
                renderRunDetail(run);
            }
        }catch(_){
            if(!detailGate.isCurrent(ticket))return;
            if(selectedRun)runDetailNext.textContent='详情刷新失败，已保留上次读取的结果。';
            else renderRunDetail({run_id:id},'读取失败');
        }finally{
            if(detailGate.finish(ticket)){
                runDetailRefreshBtn.disabled=false;
                clearRunBtn.disabled=false;
                runDetailRefreshBtn.setAttribute('aria-busy','false');
                runDetailContent.setAttribute('aria-busy','false');
                if(fromRefresh&&detailModal?.isTop()&&document.activeElement===document.body){
                    runDetailRefreshBtn.focus({preventScroll:true});
                }
            }
        }
    }
    function closeRunDetail(restoreFocus){
        detailGate.invalidate();
        if(runDetailRefreshBtn.disabled)selectedRun=null;
        detailModal.close({restoreFocus});
    }
    function openRunDetail(id,trigger){
        detailModal??=window.createAppModal(document.getElementById('strmRunDetailModal'),{
            onRequestClose(){
                closeRunDetail(true);
                if(window.history.state?.strmFromHistory)window.history.back();
                else activateStrmTab('schedule');
            },
        });
        const cached=!trigger&&selectedRun&&id===String(selectedRun.run_id)&&runTone(selectedRun.status)!=='active'
            &&!selectedRun.reasons?.includes('media_refresh_pending');
        selectedRunId=id;
        if(!cached)selectedRun=null;
        const origin=trigger||(window.history.state?.strmFromHistory&&
            [...historyList.children].find(row=>row.dataset.runId===id))||document.getElementById('strmTabButton_schedule');
        detailModal.open(origin,{initialFocus:runDetailCard});
        runDetailContent.scrollTop=0;
        if(!cached)void loadRunDetail();
    }
    runDetailRefreshBtn.addEventListener('click',loadRunDetail);

    function getDiagnosticValue(data, key){
        if(!data||!key)return 0;
        if(key in data)return data[key];
        const parts=String(key).split('.');
        let cur=data;
        for(const p of parts){
            if(cur&&typeof cur==='object'&&p in cur){
                cur=cur[p];
            }else{
                return 0;
            }
        }
        return cur;
    }
    function setDiagnosticState(message,tone='info'){
        diagnosticState.textContent=message;
        diagnosticState.dataset.tone=tone||'info';
        const banner=diagnosticState.closest('.strm-diagnostic-banner');
        if(banner)banner.dataset.tone=tone||'info';
    }
    function syncDiagnosticCleanupAction(confirmed=0){
        const available=Number(confirmed)>0;
        diagnosticCleanupBtn.classList.toggle('is-unavailable',!available);
        diagnosticCleanupBtn.setAttribute('aria-hidden',available?'false':'true');
        diagnosticCleanupBtn.disabled=!available||diagnosticLoading||diagnosticCleanupBusy;
    }
    function renderIndexDiagnostics(data,message=''){
        diagnosticSnapshot=data||{};
        document.querySelectorAll('[data-strm-diagnostic]').forEach(node=>{
            const rawVal=getDiagnosticValue(data,node.dataset.strmDiagnostic);
            const num=Number.isFinite(Number(rawVal))?Number(rawVal):0;
            if(window.MFAnim && typeof window.MFAnim.countUp === 'function'){
                window.MFAnim.countUp(node, num, {duration: 0.6});
            }else{
                node.textContent=String(num);
            }
        });
        const confirmed=Number(data.confirmed_test_artifact||0);
        const metaPending=Number(data.metadata_queue?.pending||0);
        const videoMissing=Number(data.video?.missing||0);
        const metadataMissing=Number(data.metadata?.missing||0);

        syncDiagnosticCleanupAction(confirmed);
        diagnosticResult.setAttribute('aria-busy','false');

        let defaultMsg='索引与本地输出一致，未发现可安全清理的测试残留。';
        let defaultTone='success';
        if(confirmed>0){
            defaultMsg=`确认 ${confirmed} 条隔离测试残留，可在人工确认后清理。`;
            defaultTone='warning';
        }else if(videoMissing>0){
            defaultMsg=`存在 ${videoMissing} 条 STRM 索引对应的本地 .strm 文件缺失，请检查输出目录或重新同步。`;
            defaultTone='warning';
        }else if(metaPending>0){
            defaultMsg=`元数据仍在后台排队生成（待处理 ${metaPending} 项）；这是本地生成状态，不代表云盘媒体缺失。`;
            defaultTone='info';
        }else if(metadataMissing>0){
            defaultMsg=`存在 ${metadataMissing} 条元数据索引对应的本地文件缺失，可重新执行元数据同步。`;
            defaultTone='warning';
        }
        setDiagnosticState(message||defaultMsg,message?'success':defaultTone);
        window.renderLucideIcons?.(diagnosticResult);
    }
    async function loadIndexDiagnostics(){if(diagnosticLoading)return;diagnosticLoading=true;diagnosticRefreshBtn.disabled=true;diagnosticResult.setAttribute('aria-busy','true');syncDiagnosticCleanupAction(Number(diagnosticSnapshot?.confirmed_test_artifact||0));if(diagnosticSnapshot){setDiagnosticState('后台刷新中，保留上次诊断结果…','info');}else{setDiagnosticState('正在读取索引统计…','info');}try{const response=await fetch('/api/strm/index-diagnostics');const data=await response.json();if(!response.ok)throw new Error(data.error||'诊断读取失败');renderIndexDiagnostics(data);}catch(error){diagnosticResult.setAttribute('aria-busy','false');setDiagnosticState(error.message||'诊断读取失败','error');}finally{diagnosticLoading=false;diagnosticRefreshBtn.disabled=false;syncDiagnosticCleanupAction(Number(diagnosticSnapshot?.confirmed_test_artifact||0));}}
    async function cleanupConfirmedTestIndexes(event){
        if(diagnosticCleanupBusy||!diagnosticSnapshot)return;
        const ids=[...(diagnosticSnapshot.confirmed_test_artifact_ids||[])];
        if(!ids.length){
            setDiagnosticState('当前没有可清理的测试索引。');
            return;
        }
        const confirmed=await appConfirm({trigger:event.currentTarget,title:'清理隔离测试索引',message:`将仅从数据库删除 ${ids.length} 条已二次确认的测试索引，不会删除任何文件。`,confirmText:'清理测试索引',danger:true,verifyText:'CLEAN TEST INDEX',verifyLabel:'输入 CLEAN TEST INDEX 确认清理'});
        if(!confirmed)return;
        diagnosticCleanupBusy=true;
        diagnosticCleanupBtn.disabled=true;
        diagnosticCleanupBtn.querySelector('span').textContent='清理中…';
        setDiagnosticState('正在事务内重新核验全部索引…');
        try{
            const response=await fetch('/api/strm/index-diagnostics/cleanup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:'CLEAN TEST INDEX',ids})});
            const data=await response.json();
            if(!response.ok)throw new Error(data.error||'清理失败');
            renderIndexDiagnostics(data.diagnostics,`已安全删除 ${data.deleted} 条测试索引。`);
        }catch(error){
            setDiagnosticState(error.message||'清理失败','error');
        }finally{
            diagnosticCleanupBusy=false;
            diagnosticCleanupBtn.querySelector('span').textContent='清理测试索引';
            syncDiagnosticCleanupAction(Number(diagnosticSnapshot?.confirmed_test_artifact||0));
        }
    }

    function renderFailureSources(summary){const current=failureSourceFilter.value;const rows=summary.sources||[];failureSourceFilter.innerHTML='<option value="">全部来源</option>'+rows.map(row=>`<option value="${esc(row.id)}">${esc(row.name)} (${Number(row.open||0)})</option>`).join('');failureSourceFilter.value=rows.some(row=>row.id===current)?current:'';}
    function renderFailures(payload,message=''){
        failureSnapshot=Array.isArray(payload.items)?payload.items:[];
        failureSummary=payload.summary||{};
        selectedFailures=new Set([...selectedFailures].filter(id=>failureSnapshot.some(row=>row.id===id)));
        renderFailureSources(payload.summary||{});
        const openCount=Number(payload.summary?.open||0);
        const resolvedCount=Number(payload.summary?.resolved||0);
        const summaryBox=document.getElementById('strmFailureSummary');
        if(summaryBox){
            summaryBox.innerHTML=`<span class="strm-stat-badge open"><i data-lucide="alert-circle"></i>待处理 <strong>${openCount}</strong></span><span class="strm-stat-badge resolved"><i data-lucide="check-circle-2"></i>已解决 <strong>${resolvedCount}</strong></span>`;
        }

        failurePage=Number(payload.pagination?.page||failurePage||1);
        failureTotalCount=Number(payload.pagination?.total??(payload.items?payload.items.length:0));
        failureTotalPages=Number(payload.pagination?.total_pages||Math.max(1,Math.ceil(failureTotalCount/FAILURE_PAGE_SIZE)));
        if(failurePageInfo){
            failurePageInfo.textContent=failureTotalCount?`共 ${failureTotalCount} 条 · 第 ${failurePage} / ${failureTotalPages} 页 (每页 ${FAILURE_PAGE_SIZE} 条)`:'共 0 条';
        }
        if(failurePrevBtn)failurePrevBtn.disabled=failureRetrying||failureLoading||failurePage<=1;
        if(failureNextBtn)failureNextBtn.disabled=failureRetrying||failureLoading||failurePage>=failureTotalPages||!failureTotalCount;

        failureList.replaceChildren();
        if(!failureSnapshot.length){
            const emptyTr=document.createElement('tr');
            emptyTr.innerHTML='<td colspan="4" class="table-empty">当前筛选条件下没有失败记录</td>';
            failureList.append(emptyTr);
        }else{
            failureSnapshot.forEach(row=>{
                const tr=document.createElement('tr');
                const isSelected=selectedFailures.has(row.id);
                tr.className='strm-failure-row'+(isSelected?' is-selected':'');
                tr.dataset.id=String(row.id);
                const isMetadata=row.action==='metadata';
                const actionText=isMetadata?'元数据':'STRM 生成';
                const retrying=row.status==='retrying';
                const statusText=retrying?'重试中':row.status==='open'?'待处理':'已解决';
                const stateClass=row.status==='open'?'paused':'running';
                const failCountTag=Number(row.failure_count||0)>1?`<span class="dl-task-tag is-danger">失败 ${Number(row.failure_count)} 次</span>`:'';
                const pathText=row.target_rel_path?`<div class="dl-task-path-text" title="${esc(row.target_rel_path)}"><i data-lucide="folder"></i>${esc(row.target_rel_path)}</div>`:'';
                const singleRetryBtn=row.status==='open'?`<button type="button" class="rss-btn" style="padding:3px 8px;height:26px;font-size:11px;" title="重试该项" data-retry-single="${Number(row.id)}"><i data-lucide="rotate-cw" style="width:13px;height:13px;"></i><span>重试</span></button>`:'';
                const singleDeleteBtn=`<button type="button" class="rss-btn is-danger" style="padding:3px 7px;height:26px;" title="${retrying?'重试结束后可清除':'清除此记录'}" data-delete-single="${Number(row.id)}" ${retrying?'disabled':''}><i data-lucide="trash-2" style="width:13px;height:13px;"></i></button>`;

                tr.innerHTML=`<td class="dl-task-title-cell"><div class="qb-task-title-layout"><label class="qb-task-check" title="选择失败项"><input type="checkbox" value="${Number(row.id)}" ${isSelected?'checked':''}></label><div class="qb-task-copy"><div class="dl-task-main-title" title="${esc(row.filename)}">${esc(row.filename)}</div><div class="dl-task-tags"><span class="dl-task-tag">${esc(row.source_name||row.source_id)}</span><span class="dl-task-tag">${esc(actionText)}</span>${failCountTag}${pathText}</div></div></div></td><td><div class="download-attention-message" style="max-height:52px;overflow-y:auto;font-family:var(--font-mono,monospace);font-size:11px;color:var(--danger,#ef4444);" title="${esc(row.error||'未知错误')}">${esc(row.error||'未知错误')}</div></td><td style="white-space:nowrap;"><span class="status-pill ${stateClass}">${esc(statusText)}</span></td><td style="text-align:right;white-space:nowrap;"><div style="display:inline-flex;gap:4px;justify-content:flex-end;">${singleRetryBtn}${singleDeleteBtn}</div></td>`;

                const checkbox=tr.querySelector('input');
                checkbox.disabled=row.status!=='open'||failureRetrying;
                checkbox.addEventListener('change',()=>{
                    if(checkbox.checked)selectedFailures.add(row.id);
                    else selectedFailures.delete(row.id);
                    tr.classList.toggle('is-selected',checkbox.checked);
                    syncFailureActions();
                });
                const singleRetry=tr.querySelector('[data-retry-single]');
                if(singleRetry){
                    singleRetry.addEventListener('click',()=>retryFailures({ids:[Number(row.id)]}));
                }
                const singleDelete=tr.querySelector('[data-delete-single]');
                if(singleDelete){
                    singleDelete.addEventListener('click',()=>clearFailures({ids:[Number(row.id)]},row.filename));
                }
                failureList.append(tr);
            });
        }
        window.renderLucideIcons?.(failureList);
        failureList.setAttribute('aria-busy','false');
        failureState.textContent=message||'失败项只保存稳定标识与脱敏错误；重试会重新读取云端状态。';
        syncFailureActions();
    }
    function syncFailureActions(){
        const selectableRows=failureSnapshot.filter(row=>row.status==='open');
        const openCount=selectableRows.length;
        const totalCount=failureSnapshot.length;
        const selectedCount=selectedFailures.size;

        failureList.querySelectorAll('input[type="checkbox"]').forEach(checkbox=>{
            const row=failureSnapshot.find(item=>Number(item.id)===Number(checkbox.value));
            checkbox.disabled=failureRetrying||!row||row.status!=='open';
            const rowEl=typeof checkbox?.closest==='function'?checkbox.closest('.strm-failure-row'):null;
            if(rowEl&&typeof rowEl.classList?.toggle==='function')rowEl.classList.toggle('is-selected',checkbox.checked);
        });

        if(selectAllCheckbox){
            if(selectableRows.length===0){
                selectAllCheckbox.checked=false;
                selectAllCheckbox.indeterminate=false;
                selectAllCheckbox.disabled=true;
            }else{
                selectAllCheckbox.disabled=failureRetrying||failureLoading;
                const selectableSelected=selectableRows.filter(r=>selectedFailures.has(r.id)).length;
                if(selectableSelected===selectableRows.length){
                    selectAllCheckbox.checked=true;
                    selectAllCheckbox.indeterminate=false;
                }else if(selectableSelected>0){
                    selectAllCheckbox.checked=false;
                    selectAllCheckbox.indeterminate=true;
                }else{
                    selectAllCheckbox.checked=false;
                    selectAllCheckbox.indeterminate=false;
                }
            }
        }

        retrySelectedBtn.disabled=failureRetrying||selectedCount===0;
        retryAllBtn.disabled=failureRetrying||openCount===0||failureStatusFilter.value==='resolved';
        if(clearFailuresBtn){
            clearFailuresBtn.disabled=failureRetrying||failureLoading||totalCount===0;
        }

        if(selectedFailuresCount){
            selectedFailuresCount.textContent=String(selectedCount);
            selectedFailuresCount.style.display=selectedCount>0?'inline-flex':'none';
        }
        if(failureSelectionStats){
            failureSelectionStats.textContent=`已选 ${selectedCount} 项 / 本页 ${totalCount} 条`;
        }
        if(failurePrevBtn)failurePrevBtn.disabled=failureRetrying||failureLoading||failurePage<=1;
        if(failureNextBtn)failureNextBtn.disabled=failureRetrying||failureLoading||failurePage>=failureTotalPages||!failureTotalCount;
    }
    async function loadFailures(targetPage=failurePage){
        const generation=++failureRequestGeneration;
        if(failureAbortController)failureAbortController.abort();
        const controller=typeof AbortController==='function'?new AbortController():null;
        failureAbortController=controller;
        failureLoading=true;
        failureList.setAttribute('aria-busy','true');
        failurePage=Math.max(1,Number(targetPage||1));
        if(failurePrevBtn)failurePrevBtn.disabled=true;
        if(failureNextBtn)failureNextBtn.disabled=true;
        failureState.textContent=failureSnapshot.length?'后台刷新中，保留上次失败列表…':'正在读取失败台账…';
        const query=new URLSearchParams({
            status:failureStatusFilter.value,
            page:String(failurePage),
            page_size:String(FAILURE_PAGE_SIZE),
        });
        if(failureSourceFilter.value)query.set('source_id',failureSourceFilter.value);
        if(failureActionFilter.value)query.set('action',failureActionFilter.value);
        try{
            const response=await fetch(`/api/strm/failures?${query}`,controller?{signal:controller.signal}:undefined);
            const data=await response.json();
            if(!response.ok)throw new Error(data.error||'失败台账读取失败');
            if(generation!==failureRequestGeneration)return;
            renderFailures(data);
        }catch(error){
            if(generation!==failureRequestGeneration||error?.name==='AbortError')return;
            failureList.setAttribute('aria-busy','false');
            failureState.textContent=error.message||'失败台账读取失败';
        }finally{
            if(generation===failureRequestGeneration){
                failureLoading=false;
                if(failureAbortController===controller)failureAbortController=null;
                syncFailureActions();
            }
        }
    }
    async function retryFailures(payload){
        const action=Object.freeze({
            all:payload.all===true,
            ids:Object.freeze([...(payload.ids??selectedFailures)]),
            body:JSON.stringify(payload),
        });
        if(failureRetrying||!action.all&&!action.ids.length)return;
        failureRetrying=true;
        syncFailureActions();
        try{
            const confirmed=await appConfirm({
                title:action.all?'重试当前全部失败项':'重试选中失败项',
                message:'将重新解析云端文件状态并仅执行失败动作，不复用历史签名直链。',
                confirmText:'开始重试',
            });
            if(!confirmed)return;
            failureState.textContent='正在重新解析云端状态并重试…';
            const response=await fetch('/api/strm/failures/retry',{
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:action.body,
            });
            const data=await response.json();
            if(!response.ok||data.ok===false)throw new Error(data.error||'重试失败');
            for(const id of action.ids)selectedFailures.delete(id);
            await loadFailures();
            const deferred=Number(data.deferred||0);
            const unmatched=Number(data.requested)-Number(data.matched);
            if(data.matched===0){
                failureState.textContent=action.all?'当前筛选范围已没有可重试的失败项。':'所选记录已不在待重试队列，本次未执行重试。';
            }else{
                const counts=[`解决 ${Number(data.resolved||0)}`,`仍失败 ${Number(data.failed||0)}`];
                if(deferred)counts.push(`暂缓 ${deferred}`);
                if(unmatched>0)counts.push(`未匹配 ${unmatched}`);
                counts.push(`当前剩余 ${Number(data.remaining||0)}`);
                failureState.textContent=`重试结果：${counts.join('，')}`;
            }
        }catch(error){
            failureState.textContent=error.message||'重试失败';
        }finally{
            failureRetrying=false;
            syncFailureActions();
        }
    }
    async function clearFailures(payload,name=''){
        const action=Object.freeze({
            all:payload.all===true,
            ids:Object.freeze([...(payload.ids??selectedFailures)]),
            count:payload.all===true?failureTotalCount:payload.ids.length,
            name,
            body:JSON.stringify(payload),
        });
        if(failureRetrying||failureLoading||!action.count)return;
        failureRetrying=true;
        syncFailureActions();
        try{
            const confirmed=await appConfirm({
                title:action.name?'删除失败记录':'清除筛选结果中的失败记录',
                message:`确定清除${action.name?`「${action.name}」的 1 条记录`:action.all?`当前筛选范围内的 ${action.count} 条记录`:`选中的 ${action.count} 条记录`}吗？正在重试的记录会保留，云盘文件不受影响。`,
                confirmText:'确认清除',
                danger:true,
            });
            if(!confirmed)return;
            failureState.textContent='正在清除台账记录…';
            const response=await fetch('/api/strm/failures/clear',{
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:action.body,
            });
            const data=await response.json();
            if(!response.ok||data.ok===false)throw new Error(data.error||'清除失败');
            for(const id of action.ids)selectedFailures.delete(id);
            await loadFailures();
            const deleted=Number(data.deleted||0);
            failureState.textContent=deleted?`已清除 ${deleted} 条失败记录。正在重试的记录会保留。`:'本次未清除记录。正在重试的记录会保留。';
        }catch(error){
            failureState.textContent=error.message||'清除失败';
        }finally{
            failureRetrying=false;
            syncFailureActions();
        }
    }
    const cronPreview=document.getElementById('cronPreview');
    const readCronDraft=()=>cron.value.trim();
    const cronRequestGate=createDraftRequestGate(readCronDraft,()=>{cronPreview.textContent='';});
    let cronDebounce;

    async function validateCron(){
        clearTimeout(cronDebounce);
        const value=readCronDraft();
        if(!value){
            cronRequestGate.invalidate();
            return;
        }
        const ticket=cronRequestGate.begin();
        try{
            const response=await fetch('/api/strm/schedule/validate',{
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({cron:value}),
                signal:ticket.signal,
            });
            const data=await response.json();
            if(!cronRequestGate.isCurrent(ticket))return;
            if(!response.ok)throw new Error(data.error||'Cron 校验失败');
            cronPreview.dataset.tone=data.valid?'success':'error';
            cronPreview.innerHTML=data.valid
                ? `<i data-lucide="clock"></i><span>下次运行预览 · ${esc(data.next_run)}</span>`
                : '<i data-lucide="alert-circle"></i><span>格式无效：需要 5 段 cron 表达式</span>';
        }catch(error){
            if(!cronRequestGate.isCurrent(ticket)||error.name==='AbortError')return;
            cronPreview.dataset.tone='error';
            cronPreview.textContent=error.message||'Cron 校验失败';
        }finally{
            if(cronRequestGate.finish(ticket))window.renderLucideIcons?.(cronPreview);
        }
    }

    strmBaseUrlDetectBtn.addEventListener('click',()=>loadStrmBaseUrlCandidates(true));
    strmBaseUrlCandidates.addEventListener('change',()=>{
        if(!configReady()||isBaseUrlManaged()||!strmBaseUrlCandidates.value)return;
        strmBaseUrlInput.value=strmBaseUrlCandidates.value;
        strmBaseUrlInput.dispatchEvent(new Event('input',{bubbles:true}));
        strmBaseUrlState.dataset.tone='success';strmBaseUrlState.textContent='候选地址已填入；保存后请执行一次完整刷新。';
    });
    strmBaseUrlInput.addEventListener('input',()=>{
        if(!configReady()||isBaseUrlManaged())return;
        const state=document.getElementById('strmSaveState');
        const changed=normalizeBaseUrl(strmBaseUrlInput.value)!==normalizeBaseUrl(strmBaseUrlInput.dataset.configInitialValue||'');
        if(changed){state.className='is-dirty';state.textContent='播放地址已修改，等待保存';}
    });

    document.getElementById('addStrmSourceBtn').addEventListener('click',()=>openGuangYaDirectoryPicker({modalId:'strmStandaloneDirModal',title:'批量选择 STRM 源目录',multiple:true,selected:sources,allowRoot:false,onSelect:dirs=>{sources=dirs.map(item=>({id:item.id,name:item.name}));renderSources();}}));
    const browseStrmRootBtn = document.getElementById('browseStrmRootBtn');
    if (browseStrmRootBtn) {
        browseStrmRootBtn.addEventListener('click', () => {
            const rootInput = form.querySelector('[data-key="STRM_ROOT"]');
            if (!rootInput) return;
            if (window.openGuangYaDirectoryPicker) {
                window.openGuangYaDirectoryPicker({
                    modalId: 'localMediaDirModal',
                    title: '选择 STRM 本地根目录',
                    rootId: '__roots__',
                    rootName: '本机目录',
                    allowRoot: true,
                    fetchDirectory: async (path, {signal} = {}) => {
                        const query = new URLSearchParams({path: !path || path === '__roots__' ? '__roots__' : path});
                        const res = await fetch(`/api/local-media/directories?${query.toString()}`, {signal});
                        const data = await res.json().catch(() => ({}));
                        if (!res.ok) throw new Error(data.error || '读取本地目录失败');
                        return (data.directories || []).map((item) => {
                            const itemId = String(item.id ?? item.path ?? '');
                            return {
                                id: itemId,
                                file_id: itemId,
                                name: item.name || itemId,
                                is_dir: true,
                            };
                        });
                    },
                    onSelect: (item) => {
                        const selectedPath = String(item?.id || '').trim();
                        if (selectedPath && selectedPath !== '__roots__') {
                            rootInput.value = selectedPath;
                            rootInput.dispatchEvent(new Event('input', {bubbles: true}));
                        }
                    }
                });
            }
        });
    }
    metadata.addEventListener('change',syncMetadata);

    // Preset Chip Click Events
    document.querySelectorAll('[data-ext-preset]').forEach(btn=>btn.addEventListener('click',()=>metadataTagInput.setTagsFromString(btn.dataset.extPreset)));
    document.querySelectorAll('[data-video-ext-preset]').forEach(btn=>btn.addEventListener('click',()=>videoTagInput.setTagsFromString(btn.dataset.videoExtPreset)));

    cron.addEventListener('input',()=>{
        clearTimeout(cronDebounce);
        cronRequestGate.invalidate();
        if(readCronDraft())cronDebounce=setTimeout(validateCron,350);
    });
    document.getElementById('refreshStrmStatusBtn').addEventListener('click',()=>loadStatus());
    diagnosticRefreshBtn.addEventListener('click',loadIndexDiagnostics);
    diagnosticCleanupBtn.addEventListener('click',cleanupConfirmedTestIndexes);
    document.getElementById('refreshStrmFailuresBtn').addEventListener('click',()=>loadFailures(failurePage));
    [failureSourceFilter,failureActionFilter,failureStatusFilter].forEach(node=>node.addEventListener('change',()=>{failurePage=1;loadFailures(1);}));
    retrySelectedBtn.addEventListener('click',()=>retryFailures({ids:[...selectedFailures]}));
    retryAllBtn.addEventListener('click',()=>retryFailures({all:true,source_id:failureSourceFilter.value,action:failureActionFilter.value}));
    if(failurePrevBtn)failurePrevBtn.addEventListener('click',()=>{if(failurePage>1)loadFailures(failurePage-1);});
    if(failureNextBtn)failureNextBtn.addEventListener('click',()=>{if(failurePage<failureTotalPages)loadFailures(failurePage+1);});
    if(clearFailuresBtn)clearFailuresBtn.addEventListener('click',()=>clearFailures(selectedFailures.size
        ?{ids:[...selectedFailures]}
        :{all:true,source_id:failureSourceFilter.value,action:failureActionFilter.value,status:failureStatusFilter.value}));
    if(selectAllCheckbox){
        selectAllCheckbox.addEventListener('change',()=>{
            const selectableRows=failureSnapshot.filter(row=>row.status==='open');
            if(selectAllCheckbox.checked){
                selectableRows.forEach(row=>selectedFailures.add(row.id));
            }else{
                selectableRows.forEach(row=>selectedFailures.delete(row.id));
            }
            failureList.querySelectorAll('input[type="checkbox"]').forEach(checkbox=>{
                const id=Number(checkbox.value);
                const row=failureSnapshot.find(item=>Number(item.id)===id);
                if(row&&row.status==='open'){
                    checkbox.checked=selectedFailures.has(id);
                    const rowEl=typeof checkbox?.closest==='function'?checkbox.closest('.strm-failure-row'):null;
                    if(rowEl&&typeof rowEl.classList?.toggle==='function')rowEl.classList.toggle('is-selected',checkbox.checked);
                }
            });
            syncFailureActions();
        });
    }
    async function runFullStrmSync(event){
        const confirmed=await appConfirm({trigger:event.currentTarget,title:'完整校准 STRM',message:'将按当前并发设置（默认 15 个扫描线程）遍历全部已配置目录，校准播放链接、执行安全清理，并按实际文件变化刷新媒体库。',confirmText:'开始完整校准'});
        if(!confirmed)return;
        const tracksBaseUrl=baseUrlRefreshPending;
        if(tracksBaseUrl){
            baseUrlRefreshAwaitingRun=true;
            baseUrlRefreshBaselineRunId=lastKnownStrmRunId;
            setBaseUrlRefreshState('running','正在启动完整校准…');
        }
        try{
            const response=await fetch('/api/strm/run/full',{method:'POST'});
            const data=await response.json();
            if(!response.ok)throw new Error(data.error||'启动失败');
            await loadStatus();
        }catch(error){
            if(tracksBaseUrl){baseUrlRefreshAwaitingRun=false;baseUrlRefreshPending=true;setBaseUrlRefreshState('error',error.message||'完整校准启动失败，请重试。');}
            await appAlert({type:'error',title:'启动失败',message:error.message||'无法启动完整校准'});
        }
    }
    runStrmFullBtn.addEventListener('click',runFullStrmSync);
    refreshStrmBaseUrlBtn.addEventListener('click',runFullStrmSync);
    bindAppConfigForm(form,{
        requiredKey:'STRM_SKIP_THRESHOLD_MB',
        hydrate(cfg){
            videoTagInput.setTagsFromString(cfg.STRM_VIDEO_EXTS);
            metadataTagInput.setTagsFromString(cfg.STRM_METADATA_EXTS);
            try{sources=JSON.parse(cfg.GY_STRM_SOURCE_DIRS||'[]');}catch(_){sources=[];}
            if(!Array.isArray(sources))sources=[];
            const seen=new Set();sources=sources.map((item,index)=>typeof item==='string'?{id:item,name:`源目录${index+1}`}:item).filter(item=>item&&String(item.id||'').trim()&&String(item.id)!=='0'&&!seen.has(String(item.id))&&seen.add(String(item.id))).map((item,index)=>({id:String(item.id),name:String(item.name||`源目录${index+1}`)}));
            renderSources();
            syncMetadata();
            syncBaseUrlControlAvailability();
            ensureStrmTabLoaded(activeStrmTab);
        },
        async persist(){
            const baseUrlChanged=!isBaseUrlManaged()
                &&normalizeBaseUrl(strmBaseUrlInput.dataset.configInitialValue)!==normalizeBaseUrl(strmBaseUrlInput.value);
            const pending=(await saveAppConfig(form)).__hasPendingConfigChanges;
            let message=pending?'':'STRM 设置已保存';
            if(baseUrlChanged){
                baseUrlRefreshPending=true;
                baseUrlRefreshAwaitingRun=false;
                setBaseUrlRefreshState('pending');
                message=pending?'上一版播放地址已保存，仍有未保存更改。完整刷新待执行':'播放地址已保存，待完整刷新 STRM';
            }
            void validateCron();void loadStatus();
            return {pending,message};
        },
    });
    activateStrmFragment();
    // 运行编号在查询参数中，跨编号或返回列表时浏览器可能只触发 popstate。
    window.addEventListener?.('popstate',activateStrmFragment);
    window.addEventListener?.('hashchange',activateStrmFragment);
    if(globalThis.__MEDIAFLUX_STRM_TEST_HOOK__)globalThis.__MEDIAFLUX_STRM_TEST_API__={renderFailures,retryFailures,loadFailures,clearFailures,renderStatus,snapshot:()=>failureSnapshot};
})();
