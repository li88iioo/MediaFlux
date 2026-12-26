(() => {
    const $ = (id) => document.getElementById(id);
    const esc = (value) => {
        const node = document.createElement('div');
        node.textContent = value == null ? '' : String(value);
        return node.innerHTML;
    };
    const api = async (path, options = {}) => {
        const response = await fetch(path, {
            headers: {'Content-Type': 'application/json'},
            ...options,
        });
        let data = {};
        try { data = await response.json(); } catch {}
        if (!response.ok) throw new Error(data.error || '请求失败');
        return data;
    };

    async function loadTaskPages() {
        const rows = [];
        let before = 0;
        do {
            const page = await api('/api/local-media/tasks' + (before ? `?before_id=${before}` : ''));
            if (!Array.isArray(page.tasks)) throw new Error('整理日志响应结构无效');
            rows.push(...page.tasks);
            if (!page.has_more) return {tasks: rows};
            const next = Number(page.next);
            if (!Number.isSafeInteger(next) || next <= 0 || (before && next >= before)) {
                throw new Error('整理日志分页游标无效');
            }
            before = next;
        } while (before);
    }

    const categoryLabels = {
        default: '默认', movie: '电影', tv: '剧集', anime: '动漫',
        documentary: '纪录片', variety: '综艺', concert: '演唱会', kids: '儿童节目',
    };
    const archiveFolderNames = {
        movie: ['电影', '電影', 'movie', 'movies'],
        tv: ['剧集', '劇集', '电视剧', '電視劇', 'tv', 'tv shows'],
        anime: ['动漫', '動漫', '动画', '動畫', 'anime'],
        documentary: ['纪录片', '紀錄片', 'documentary', 'documentaries'],
        variety: ['综艺', '綜藝', 'variety', 'variety shows'],
        concert: ['演唱会', '演唱會', 'concert', 'concerts'],
        kids: ['儿童', '兒童', '儿童节目', '兒童節目', 'kids'],
    };
    const states = {
        waiting_stable: ['等待执行', 'paused'], recognizing: ['识别中', 'running'],
        requires_manual: ['待确认', 'paused'], planned: ['已规划', 'running'],
        moving: ['移动中', 'running'], verifying: ['校验中', 'running'],
        refreshing: ['刷新中', 'running'], completed: ['已完成', 'done'],
        failed: ['失败', 'failed'], rolling_back: ['回滚中', 'failed'],
    };
    const triggerLabels = {
        manual: '手动整理', qb_completed: 'qB 完成', scan: '手动扫描', retry: '重新入队',
    };

    let sources = [];
    let tasks = [];
    let mediaItems = [];
    let mediaItemSources = [];
    let mediaBrowse = {
        sourceId: 0, sourceName: '', rootPath: '', currentPath: '', parentPath: '', breadcrumbs: [],
    };
    let mediaBrowseRequestSerial = 0;
    let inspection = null;
    let inspectScrapeTarget = null;
    let repreviewSelection = null;
    let lastPreview = null;
    let appliedPreviewContext = null;
    let previewRequestSerial = 0;
    let searchRequestSerial = 0;
    let externalHintsRequestSerial = 0;
    let inspectionRequestSerial = 0;
    let hasLoadedLocalMedia = false;
    const loadedResources = {sources: false, tasks: false, items: false};
    let refreshing = false;
    let refreshQueued = false;
    let queuedManualRefresh = false;
    let queuedItemRefresh = false;
    let refreshPromise = Promise.resolve();
    let sourceSignature = '';
    let taskSignature = '';
    let renderedFilter = '';
    let itemSignature = '';
    let renderedItemFilter = '';
    let activeMediaItem = null;
    let activeContextItem = null;
    let activeContextTrigger = null;
    let deleteConfirmationPending = false;
    let itemContextMenuOpenedAt = 0;
    const mediaItemMap = new Map();
    let taskDisplayLimit = 60;
    const selectedTaskIds = new Set();
    let taskDetailRequestSerial = 0;
    const INITIAL_LOADING_DELAY_MS = 400;
    const INITIAL_LOADING_MIN_MS = 320;
    let initialLoadingTimer = null;
    let initialLoadingShownAt = 0;
    let pollTimer = null;
    const activeTaskStates = new Set(['waiting_stable', 'recognizing', 'planned', 'moving', 'verifying', 'refreshing', 'rolling_back']);

    function icons(root = document) {
        if (window.renderLucideIcons) window.renderLucideIcons(root);
        else if (window.lucide) window.lucide.createIcons({attrs: {'stroke-width': 1.8, 'aria-hidden': 'true'}, nameAttr: 'data-lucide', root});
    }

    function setBusy(button, busy, label) {
        if (!button) return;
        button.disabled = busy;
        const text = button.querySelector('[data-button-label]') || button.lastChild;
        if (text) text.textContent = label;
    }

    function lockElementHeight(element) {
        if (!element) return () => {};
        const height = element.getBoundingClientRect().height;
        if (height > 0) element.style.minHeight = `${Math.ceil(height)}px`;
        return () => window.requestAnimationFrame(() => window.requestAnimationFrame(() => { element.style.minHeight = ''; }));
    }

    function armInitialLoading() {
        window.clearTimeout(initialLoadingTimer);
        initialLoadingTimer = null;
        initialLoadingShownAt = 0;
        const nodes = [...document.querySelectorAll('.lm-tab-panel.active .lm-initial-loading')];
        if (!nodes.length) return;
        initialLoadingTimer = window.setTimeout(() => {
            initialLoadingTimer = null;
            const connected = nodes.filter((node) => node.isConnected && node.closest('.lm-tab-panel.active'));
            if (!connected.length) return;
            initialLoadingShownAt = performance.now();
            connected.forEach((node) => {
                node.classList.add('is-visible');
                node.setAttribute('aria-hidden', 'false');
            });
        }, INITIAL_LOADING_DELAY_MS);
    }

    async function settleInitialLoading() {
        window.clearTimeout(initialLoadingTimer);
        initialLoadingTimer = null;
        if (!initialLoadingShownAt) return;
        const remaining = INITIAL_LOADING_MIN_MS - (performance.now() - initialLoadingShownAt);
        if (remaining > 0) {
            await new Promise((resolve) => window.setTimeout(resolve, remaining));
        }
        initialLoadingShownAt = 0;
    }

    function animateLocalCount(id, value, animate = true) {
        const target = $(id);
        if (!target) return;
        if (animate && window.MFAnim) window.MFAnim.countUp(target, value, {duration: 0.6});
        else target.textContent = String(value);
    }

    function pollingDelay() {
        return tasks.some((task) => activeTaskStates.has(task.status)) ? 10000 : 45000;
    }

    function invalidatePreview() {
        previewRequestSerial += 1;
        lastPreview = null;
        appliedPreviewContext = null;
        $('lmScrapeModal')?.querySelector('.lm-scrape-dialog')?.classList.remove('has-plan');
        setBusy($('lmExecuteBtn'), true, '确认并开始整理');
    }

    function setPreviewControlsBusy(busy) {
        const mustReinspect = Boolean(repreviewSelection);
        document.querySelectorAll('[data-candidate]').forEach((button) => { button.disabled = busy || mustReinspect; });
        const label = mustReinspect ? '重新预览' : (busy ? '生成计划中' : (activeNsfwSource() ? '识别番号' : '自动匹配'));
        setBusy($('lmAutoPreviewBtn'), busy, label);
        if (busy && $('lmExecuteBtn')) $('lmExecuteBtn').disabled = true;
    }

    function setInspectionControlsBusy(busy, activeButton = null) {
        document.querySelectorAll('[data-review-task], [data-open-item-menu]').forEach((button) => {
            if (button !== activeButton) button.disabled = busy;
        });
    }

    function renderInitialResourceFailure(resource, message) {
        const text = esc(message || '无法读取本地媒体数据，请稍后重试。');
        if (resource === 'sources') {
            $('lmSourceGrid').innerHTML = `<div class="lm-empty-state is-error"><div class="lm-empty-icon is-error"><i data-lucide="alert-circle"></i></div><strong>来源读取失败</strong><p>${text}</p></div>`;
            icons($('lmSourceGrid'));
            return;
        }
        if (resource === 'tasks') {
            $('lmReviewList').innerHTML = `<div class="lm-empty-state is-error"><div class="lm-empty-icon is-error"><i data-lucide="alert-circle"></i></div><strong>待确认任务读取失败</strong><p>${text}</p></div>`;
            $('lmTaskList').innerHTML = `<tr class="is-empty-row"><td colspan="7" class="table-empty"><div class="lm-table-empty-wrap"><i data-lucide="alert-circle"></i><span>整理日志读取失败：${text}</span></div></td></tr>`;
            icons($('lmReviewList'));
            icons($('lmTaskList'));
            return;
        }
        renderInitialMediaItemsFailure(message);
    }

    function renderInitialMediaItemsFailure(message) {
        const text = esc(message || '无法读取本地媒体条目，请稍后重试。');
        $('lmMediaItems').innerHTML = `<div class="lm-empty-state is-error"><div class="lm-empty-icon is-error"><i data-lucide="alert-circle"></i></div><strong>本地条目读取失败</strong><p>${text}</p></div>`;
        icons($('lmMediaItems'));
    }

    function setRefreshFailure(error = null) {
        const button = $('lmRefreshBtn');
        const message = error?.message || '';
        document.querySelector('.lm-page')?.toggleAttribute('data-refresh-error', Boolean(message));
        if (button) button.title = message ? `最近一次自动刷新失败：${message}` : '刷新本地媒体数据';
    }

    function schedulePoll() {
        window.clearTimeout(pollTimer);
        pollTimer = null;
        if (document.hidden) return;
        pollTimer = window.setTimeout(async () => {
            await loadAll(false);
            schedulePoll();
        }, pollingDelay());
    }

    function sourceCard(source) {
        const targetItems = source.targets || [];
        const automatic = Boolean(source.enabled);
        const inPlace = savedArchiveMode(source.local_root, targetItems) === 'in-place';
        const recognitionText = source.media_type === 'nsfw'
            ? '成人番号专用'
            : ({movie: '仅电影', tv: '剧集 / 动漫'}[source.media_type] || '自动识别');
        const triggerText = `${automatic ? 'qB 完成自动接管' : '仅手动整理'} · ${recognitionText}`;
        const targetPaths = targetItems.map((target) => `${archiveTargetLabel(target.category)}: ${target.path}`).join('\n');
        const chips = targetItems.length
            ? targetItems.slice(0, 4).map((target) => `<span title="${esc(target.path).replaceAll('"', '&quot;')}">${esc(`${inPlace ? '原地 · ' : ''}${archiveTargetLabel(target.category)}`)}</span>`).join('')
                + (targetItems.length > 4 ? `<span>+${targetItems.length - 4}</span>` : '')
            : '<span>未配置目标</span>';
        return `
            <article class="lm-source-card ${automatic ? '' : 'is-disabled'}">
                <div class="lm-source-top">
                    <span class="lm-source-icon"><i data-lucide="folder-cog"></i></span>
                    <div class="lm-source-identity">
                        <strong title="${esc(source.name)}">${esc(source.name)}</strong>
                        <small>${esc(triggerText)} · ${targetItems.length} 个归档目标</small>
                    </div>
                    <span class="status-pill ${automatic ? 'done' : ''}">${automatic ? '自动' : '手动'}</span>
                </div>
                <div class="lm-source-route">
                    <div><b>qB 路径</b><span title="${esc(source.qb_path_prefix)}">${esc(source.qb_path_prefix || '与本地路径相同')}</span></div>
                    <div><b>本机路径</b><span title="${esc(source.local_root)}">${esc(source.local_root)}</span></div>
                </div>
                <div class="lm-source-targets" title="${esc(targetPaths).replaceAll('"', '&quot;')}">${chips}</div>
                <div class="lm-source-actions">
                    <button class="jump-btn" type="button" data-edit-source="${source.id}"><i data-lucide="settings-2"></i>编辑</button>
                    <button class="jump-btn danger" type="button" data-delete-source="${source.id}"><i data-lucide="trash-2"></i>删除</button>
                </div>
            </article>`;
    }

    function renderSources(force = false, animate = false) {
        const signature = JSON.stringify(sources);
        if (!force && signature === sourceSignature) {
            syncMediaSourceFilter();
            return;
        }
        sourceSignature = signature;
        const grid = $('lmSourceGrid');
        const releaseHeight = animate ? lockElementHeight(grid) : () => {};
        grid.innerHTML = sources.length
            ? sources.map(sourceCard).join('')
            : `<div class="lm-empty-state">
                <div class="lm-empty-icon"><i data-lucide="folder-plus"></i></div>
                <strong>暂无媒体来源配置</strong>
                <p>配置 qBittorrent 下载路径或本地媒体目录映射，即可开启自动整理与刮削。</p>
            </div>`;
        animateLocalCount('lmSourceCount', sources.length, animate);
        const sourcesBadge = $('lmSourcesTabBadge');
        if (sourcesBadge) sourcesBadge.textContent = sources.length;

        const select = $('lmItemSourceFilter');
        const previous = select?.value || '';
        if (select) {
            select.innerHTML = '<option value="">全部来源</option>' + sources
                .map((source) => `<option value="${source.id}">${esc(source.name)}</option>`)
                .join('');
            if (sources.some((source) => String(source.id) === previous)) select.value = previous;
            syncMediaSourceFilter();
        }
        icons(grid);
        releaseHeight();
    }

    function taskDisplayName(task) {
        return task?.display_name || task?.content_name || '未命名';
    }

    function taskWorkflowAction(task) {
        if (task.qb_retirement_retryable) {
            return `<button class="jump-btn" type="button" data-retry-qb-removal="${task.id}"><i data-lucide="rotate-ccw"></i>重试移除种子</button>`;
        }
        if (task.interrupted_write && ['requires_manual', 'failed'].includes(task.status)) {
            return `<button class="jump-btn" type="button" data-retry="${task.id}"><i data-lucide="shield-check"></i>核验重试</button>`;
        }
        if (task.status === 'requires_manual') {
            return `<button class="jump-btn" type="button" data-review-task="${task.id}"><i data-lucide="search-check"></i>人工确认</button>`;
        }
        return task.status === 'failed'
            ? `<button class="jump-btn" type="button" data-retry="${task.id}"><i data-lucide="rotate-ccw"></i>重试</button>` : '';
    }

    function taskRow(task) {
        const state = states[task.status] || [task.status, ''];
        const selected = selectedTaskIds.has(Number(task.id));
        const selectTitle = task.clearable ? '选择此条整理日志' : '运行中或仍有待执行确认的日志不可清除';
        return `
            <tr data-task-row="${task.id}" class="${selected ? 'is-selected' : ''}">
                <td class="lm-task-select-cell" data-label="选择"><input class="lm-task-row-select" type="checkbox" data-task-select="${task.id}" ${selected ? 'checked' : ''} ${task.clearable ? '' : 'disabled'} aria-label="${esc(selectTitle)}" title="${esc(selectTitle)}"></td>
                <td class="lm-task-title" data-label="日志"><strong>${esc(taskDisplayName(task))}</strong><span>${esc(task.error || task.warning || '')}</span></td>
                <td data-label="来源">${esc(task.source_name || '—')}</td>
                <td data-label="触发">${esc(triggerLabels[task.trigger] || task.trigger || '—')}</td>
                <td data-label="状态"><span class="status-pill ${state[1]}">${esc(state[0])}</span></td>
                <td data-label="更新时间">${esc(task.updated_at || task.created_at || '—')}</td>
                <td data-label="操作"><div class="lm-task-actions"><button class="jump-btn" type="button" data-task-detail="${task.id}"><i data-lucide="file-search"></i>详情</button>${taskWorkflowAction(task)}</div></td>
            </tr>`;
    }

    function filteredTasks() {
        const filter = $('lmTaskFilter').value;
        const query = $('lmTaskSearch').value.trim().toLocaleLowerCase();
        return tasks.filter((task) => {
            if (filter && task.status !== filter) return false;
            if (!query) return true;
            const stateLabel = states[task.status]?.[0] || task.status || '';
            const haystack = [
                task.display_name, task.content_name, task.source_name, task.trigger, triggerLabels[task.trigger],
                task.status, stateLabel, task.error, task.warning, task.tmdb_id,
            ].filter(Boolean).join('\n').toLocaleLowerCase();
            return haystack.includes(query);
        });
    }

    function updateTaskSelectionState(filtered = filteredTasks()) {
        const taskById = new Map(tasks.map((task) => [Number(task.id), task]));
        [...selectedTaskIds].forEach((taskId) => {
            if (!taskById.get(taskId)?.clearable) selectedTaskIds.delete(taskId);
        });
        const selectable = filtered.filter((task) => task.clearable);
        const selectedInFilter = selectable.filter((task) => selectedTaskIds.has(Number(task.id))).length;
        const selectAll = $('lmTaskSelectAll');
        $('lmTaskSelectAllLabel').hidden = false;
        selectAll.disabled = selectable.length === 0;
        selectAll.checked = selectable.length > 0 && selectedInFilter === selectable.length;
        selectAll.indeterminate = selectedInFilter > 0 && selectedInFilter < selectable.length;
        $('lmTaskSelectionCount').textContent = String(selectedTaskIds.size);
        $('lmClearTasksBtn').disabled = selectedTaskIds.size === 0;
    }

    function renderTasks(force = false, animate = false) {
        const filter = $('lmTaskFilter').value;
        const query = $('lmTaskSearch').value.trim().toLocaleLowerCase();
        const signature = JSON.stringify(tasks.map((task) => [
            task.id, task.display_name, task.content_name, task.source_name, task.trigger, task.status,
            task.updated_at, task.created_at, task.error, task.warning, task.tmdb_id, task.clearable, task.interrupted_write,
            task.qb_retirement_retryable,
        ]));
        const viewSignature = `${filter}\u0000${query}`;
        if (!force && signature === taskSignature && viewSignature === renderedFilter) return;
        taskSignature = signature;
        renderedFilter = viewSignature;

        const filtered = filteredTasks();
        const visible = filtered.slice(0, taskDisplayLimit);
        const taskList = $('lmTaskList');
        const releaseTaskHeight = animate ? lockElementHeight(taskList.closest('.lm-task-table-wrap')) : () => {};
        taskList.innerHTML = visible.length
            ? visible.map(taskRow).join('')
            : `<tr class="is-empty-row"><td colspan="7" class="table-empty"><div class="lm-table-empty-wrap"><i data-lucide="inbox"></i><span>${filter || query ? '暂无符合筛选条件的整理日志' : '暂无整理日志'}</span></div></td></tr>`;

        const remaining = Math.max(0, filtered.length - visible.length);
        $('lmTaskMore').hidden = remaining === 0;
        $('lmLoadMoreTasksBtn').querySelector('[data-button-label]').textContent = remaining
            ? `再显示 ${Math.min(60, remaining)} 条 · 剩余 ${remaining} 条`
            : '显示更多';

        const review = tasks.filter((task) => task.status === 'requires_manual' || task.qb_retirement_retryable);
        const reviewList = $('lmReviewList');
        const releaseReviewHeight = animate ? lockElementHeight(reviewList) : () => {};
        reviewList.innerHTML = review.length
            ? review.slice(0, 30).map((task) => `
                <article class="lm-review-item">
                    <div><strong>${esc(taskDisplayName(task))}</strong><span>${esc(task.error || (task.qb_retirement_retryable ? '文件已归档，qB 种子待移除' : '需要重新指定 TMDB 信息'))}</span></div>
                    ${taskWorkflowAction(task)}
                </article>`).join('')
            : `<div class="lm-empty-state">
                <div class="lm-empty-icon is-success"><i data-lucide="check-circle-2"></i></div>
                <strong>暂无待确认任务</strong>
                <p>当前所有媒体任务识别置信度正常，无命名冲突或需人工复核的条目。</p>
            </div>`;

        animateLocalCount('lmReviewCount', review.length, animate);
        $('lmReviewBadge').textContent = review.length;
        const tasksBadge = $('lmTasksTabBadge');
        if (tasksBadge) tasksBadge.textContent = tasks.length;
        const reviewTabBtn = $('lmTabReviewBtn');
        if (reviewTabBtn) reviewTabBtn.classList.toggle('has-issues', review.length > 0);
        animateLocalCount('lmPendingCount', tasks.filter((task) => !['completed', 'failed'].includes(task.status)).length, animate);
        updateTaskSelectionState(filtered);
        icons(taskList);
        icons(reviewList);
        releaseTaskHeight();
        releaseReviewHeight();
    }

    function formatItemSize(value) {
        const size = Number(value);
        if (!Number.isFinite(size) || size < 0) return '—';
        if (size < 1024) return `${size} B`;
        const units = ['KB', 'MB', 'GB', 'TB'];
        let current = size / 1024;
        let index = 0;
        while (current >= 1024 && index < units.length - 1) {
            current /= 1024;
            index += 1;
        }
        return `${current >= 10 ? current.toFixed(0) : current.toFixed(1)} ${units[index]}`;
    }

    function formatItemDate(value) {
        if (!value) return '—';
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return '—';
        return date.toLocaleString('zh-CN', {hour12: false});
    }

    function taskDetailField(label, value, {code = false} = {}) {
        const safeValue = value == null || value === '' ? '—' : String(value);
        return `<div class="lm-task-detail-field"><span>${esc(label)}</span>${code ? `<code>${esc(safeValue)}</code>` : `<strong>${esc(safeValue)}</strong>`}</div>`;
    }

    function localMediaTypeLabel(value) {
        return {movie: '电影', tv: '剧集'}[value] || value || '—';
    }

    function localMediaCategoryLabel(value) {
        return {
            default: '', movie: '电影', tv: '剧集', anime: '动漫',
            documentary: '纪录片', variety: '综艺', concert: '演唱会', kids: '少儿',
        }[value] ?? value ?? '';
    }

    function episodeListLabel(values) {
        const episodes = [...new Set((Array.isArray(values) ? values : [])
            .map((value) => Number(value))
            .filter((value) => Number.isInteger(value) && value > 0))].sort((a, b) => a - b);
        if (!episodes.length) return '';
        const episode = (value) => `E${String(value).padStart(2, '0')}`;
        const consecutive = episodes.every((value, index) => !index || value === episodes[index - 1] + 1);
        if (episodes.length === 1) return episode(episodes[0]);
        if (consecutive) return `${episode(episodes[0])}–${episode(episodes[episodes.length - 1])}`;
        if (episodes.length <= 4) return episodes.map(episode).join('、');
        return `${episodes.length} 集`;
    }

    function recognitionPosition(media, recognition, task) {
        const mediaType = media?.media_type || task.media_type || '';
        if (mediaType === 'movie') return '不适用';
        const seasons = Array.isArray(media?.seasons) ? media.seasons : [];
        if (!seasons.length) {
            if (mediaType !== 'tv') return '—';
            const season = task.season == null ? '—' : task.season;
            const episode = task.episode == null ? '—' : task.episode;
            return `第 ${season} 季 / 第 ${episode} 集`;
        }
        if (seasons.length > 1) {
            const episodes = seasons.reduce((total, item) => total + (Array.isArray(item.episodes) ? item.episodes.length : 0), 0);
            return `${seasons.length} 季${episodes ? ` · ${episodes} 集` : ''}`;
        }
        const current = seasons[0] || {};
        const season = current.season == null
            ? ''
            : current.season === 0 ? '特别篇' : `S${String(current.season).padStart(2, '0')}`;
        const episodes = episodeListLabel(current.episodes);
        return [season, episodes].filter(Boolean).join(' · ') || `${recognition.file_count || media?.file_count || 0} 个视频`;
    }

    function recognitionDisplay(task, recognition) {
        const media = Array.isArray(recognition?.media) ? recognition.media : [];
        if (media.length > 1) {
            return {
                title: `多媒体整理任务 · ${recognition.media_count || media.length} 项`,
                tmdb: `${recognition.media_count || media.length} 个媒体`,
                mediaType: '混合',
                position: `${recognition.file_count || media.reduce((sum, item) => sum + Number(item.file_count || 0), 0) || media.length} 个视频`,
            };
        }
        const primary = media[0] || null;
        const categories = Array.isArray(primary?.categories)
            ? primary.categories.map(localMediaCategoryLabel).filter(Boolean)
            : [];
        const mediaType = primary?.media_type || task.media_type || '';
        return {
            title: [primary?.title || task.title, primary?.year || task.year].filter(Boolean).join(' · '),
            tmdb: primary?.tmdb_id || task.tmdb_id || '',
            mediaType: [localMediaTypeLabel(mediaType), ...categories.slice(0, 1)].filter((value, index, all) => value && all.indexOf(value) === index).join(' · '),
            position: recognitionPosition(primary, recognition || {}, task),
        };
    }

    function renderTaskSteps(steps) {
        const attempts = new Map();
        const labels = {pending: '待执行', running: '执行中', completed: '已完成', failed: '失败', rolled_back: '已回滚'};
        for (const step of steps) {
            const attempt = step.attempt ?? 1;
            if (!attempts.has(attempt)) attempts.set(attempt, []);
            attempts.get(attempt).push(step);
        }
        return Array.from(attempts, ([attempt, members]) => `
            <div class="lm-task-detail-section-head"><div><strong>第 ${esc(attempt)} 次执行</strong><span>${members[0].current_attempt === false ? '历史尝试' : '当前尝试'}</span></div></div>
            <div class="lm-task-step-list">${members.map((step) => `
                <article class="lm-task-step ${step.error ? 'is-failed' : step.status === 'completed' ? 'is-completed' : ''}">
                    <span class="lm-task-step-index">${esc(step.step_index ?? '—')}</span>
                    <div><strong>${esc(step.action || '操作')}</strong><span>${esc(labels[step.status] || step.status || '—')} · ${esc(formatItemDate(step.finished_at || step.started_at))}</span>${step.error ? `<p>${esc(step.error)}</p>` : ''}</div>
                </article>`).join('')}</div>`).join('');
    }

    function renderTaskDetail(data) {
        const task = data.task || {};
        const recognition = data.recognition || {};
        const display = recognitionDisplay(task, recognition);
        const state = states[task.status] || [task.status || '未知', ''];
        const recognitionSource = {
            recognition: '整理识别结果',
            manual_selection: '人工选择结果',
            manual_selection_with_history: '人工选择 · 历史路径补全',
            history_inferred: '历史目标路径推断',
        }[recognition.source] || '';
        const items = Array.isArray(data.items) ? data.items : [];
        const steps = Array.isArray(data.steps) ? data.steps : [];
        $('lmTaskDetailTitle').textContent = taskDisplayName(task) || `整理日志 #${task.id || ''}`;
        $('lmTaskDetailSubtitle').textContent = `${task.source_name || '已删除来源'} · 日志 #${task.id || '—'}`;
        $('lmTaskDetailBody').innerHTML = `
            <section class="lm-task-detail-overview">
                <div class="lm-task-detail-status"><span class="status-pill ${state[1]}">${esc(state[0])}</span><span>${esc(triggerLabels[task.trigger] || task.trigger || '未知触发')}</span>${recognitionSource ? `<span class="lm-task-detail-origin">${esc(recognitionSource)}</span>` : ''}</div>
                <div class="lm-task-detail-grid">
                    ${taskDetailField('媒体标题', display.title)}
                    ${taskDetailField('TMDB', display.tmdb)}
                    ${taskDetailField('媒体类型', display.mediaType)}
                    ${taskDetailField('季 / 集', display.position)}
                    ${taskDetailField('尝试次数', task.attempts ?? 0)}
                    ${taskDetailField('创建时间', formatItemDate(task.created_at))}
                    ${taskDetailField('更新时间', formatItemDate(task.updated_at))}
                    ${taskDetailField('完成时间', formatItemDate(task.completed_at))}
                    ${taskDetailField('来源路径', task.content_path, {code: true})}
                </div>
                ${task.error ? `<div class="lm-task-detail-notice is-error"><i data-lucide="circle-x"></i><div><strong>错误</strong><span>${esc(task.error)}</span></div></div>` : ''}
                ${task.warning ? `<div class="lm-task-detail-notice"><i data-lucide="triangle-alert"></i><div><strong>提示</strong><span>${esc(task.warning)}</span></div></div>` : ''}
            </section>
            <section class="lm-task-detail-section">
                <div class="lm-task-detail-section-head"><div><strong>文件成员</strong><span>${items.length} 项</span></div><small>展示来源、目标与执行结果</small></div>
                <div class="lm-task-detail-list">${items.length ? items.map((item) => `
                    <article class="lm-task-detail-item">
                        <div><strong>${esc(item.role || item.action || '文件')}</strong><span>${esc(formatItemSize(item.size))} · ${esc(item.status || '—')}</span></div>
                        <code>${esc(item.source_path || '—')}</code>
                        ${item.target_path ? `<code class="is-target">→ ${esc(item.target_path)}</code>` : ''}
                        ${item.error ? `<p>${esc(item.error)}</p>` : ''}
                    </article>`).join('') : '<div class="lm-task-detail-empty">暂无文件成员记录</div>'}</div>
            </section>
            <section class="lm-task-detail-section">
                <div class="lm-task-detail-section-head"><div><strong>执行步骤</strong><span>${steps.length} 步</span></div><small>按执行尝试查看步骤</small></div>
                ${steps.length ? renderTaskSteps(steps) : '<div class="lm-task-detail-empty">暂无执行步骤记录</div>'}
            </section>
            ${task.rules_snapshot ? `<details class="lm-task-rules"><summary>查看规则快照</summary><pre>${esc(task.rules_snapshot)}</pre></details>` : ''}`;
        icons($('lmTaskDetailBody'));
    }

    function itemToken(item) {
        return encodeURIComponent(`${item.source_id}\u0000${item.path}`);
    }

    function mediaItemsUrl(sourceId = mediaBrowse.sourceId, path = mediaBrowse.currentPath) {
        if (!sourceId) return '/api/local-media/items';
        const params = new URLSearchParams({source_id: String(sourceId)});
        if (path) params.set('path', path);
        return `/api/local-media/items?${params.toString()}`;
    }

    function applyMediaItemData(data) {
        mediaItems = data?.items || [];
        mediaItemSources = data?.sources || [];
        const browse = data?.browse;
        mediaBrowse = browse ? {
            sourceId: Number(browse.source_id || 0),
            sourceName: browse.source_name || '',
            rootPath: browse.root_path || '',
            currentPath: browse.current_path || '',
            parentPath: browse.parent_path || '',
            breadcrumbs: Array.isArray(browse.breadcrumbs) ? browse.breadcrumbs : [],
        } : {
            sourceId: 0, sourceName: '', rootPath: '', currentPath: '', parentPath: '', breadcrumbs: [],
        };
        syncMediaSourceFilter();
        renderMediaBreadcrumb();
    }

    function syncMediaSourceFilter() {
        const select = $('lmItemSourceFilter');
        if (!select) return;
        select.disabled = Boolean(mediaBrowse.sourceId);
        if (mediaBrowse.sourceId) select.value = String(mediaBrowse.sourceId);
    }

    function renderMediaBreadcrumb() {
        const breadcrumb = $('lmMediaBreadcrumb');
        const home = $('lmMediaBrowseHome');
        const up = $('lmMediaBrowseUp');
        if (!breadcrumb || !home || !up) return;
        const browsing = Boolean(mediaBrowse.sourceId);
        home.disabled = !browsing;
        up.disabled = !mediaBrowse.parentPath;
        breadcrumb.innerHTML = browsing && mediaBrowse.breadcrumbs.length
            ? mediaBrowse.breadcrumbs.map((item, index) => {
                const isCurrent = index === mediaBrowse.breadcrumbs.length - 1;
                return `${index ? '<i data-lucide="chevron-right"></i>' : ''}${isCurrent
                    ? `<span aria-current="page" title="${esc(item.path)}">${esc(item.name)}</span>`
                    : `<button type="button" data-media-breadcrumb="${index}" title="${esc(item.path)}">${esc(item.name)}</button>`}`;
            }).join('')
            : '<span aria-current="page">所有已配置来源</span>';
        icons(breadcrumb);
    }

    async function loadMediaDirectory(sourceId = 0, path = '', {resetFilter = true} = {}) {
        const requestSerial = ++mediaBrowseRequestSerial;
        const list = $('lmMediaItems');
        const releaseHeight = lockElementHeight(list);
        list.classList.add('is-navigating');
        list.setAttribute('aria-busy', 'true');
        try {
            const data = await api(mediaItemsUrl(sourceId, path));
            if (requestSerial !== mediaBrowseRequestSerial) return false;
            if (resetFilter) {
                $('lmItemFilter').value = '';
                if (!sourceId) $('lmItemSourceFilter').value = '';
            }
            applyMediaItemData(data);
            renderMediaItems(true, false);
            return true;
        } catch (error) {
            if (requestSerial === mediaBrowseRequestSerial) {
                appAlert({type: 'error', title: '目录读取失败', message: error.message});
            }
            return false;
        } finally {
            if (requestSerial === mediaBrowseRequestSerial) {
                list.classList.remove('is-navigating');
                list.removeAttribute('aria-busy');
                releaseHeight();
            }
        }
    }

    function renderMediaItems(force = false, animate = false) {
        const query = ($('lmItemFilter')?.value || '').trim().toLocaleLowerCase();
        const sourceFilter = $('lmItemSourceFilter')?.value || '';
        const signature = JSON.stringify(mediaItems.map((item) => [
            item.source_id, item.name, item.path, item.kind, item.size, item.modified_at,
            item.organize_ready, item.deletable, item.delete_disabled_reason, item.relative_path, item.identity,
        ]));
        const filterSignature = `${query}\u0000${sourceFilter}`;
        if (!force && signature === itemSignature && filterSignature === renderedItemFilter) return;
        itemSignature = signature;
        renderedItemFilter = filterSignature;
        mediaItemMap.clear();
        mediaItems.forEach((item) => mediaItemMap.set(itemToken(item), item));
        const visible = mediaItems.filter((item) => {
            if (sourceFilter && String(item.source_id) !== sourceFilter) return false;
            if (!query) return true;
            return `${item.name} ${item.source_name} ${item.path}`.toLocaleLowerCase().includes(query);
        });
        const list = $('lmMediaItems');
        const releaseHeight = animate ? lockElementHeight(list) : () => {};
        list.innerHTML = visible.length
            ? visible.map((item) => {
                const token = itemToken(item);
                const kindLabel = item.kind === 'directory' ? '目录' : '视频';
                const note = item.kind === 'directory'
                    ? `点击进入 · ${item.path}`
                    : item.organize_ready ? item.path : '未配置可写归档目标';
                return `
                    <article class="lm-media-row ${item.organize_ready ? '' : 'is-unready'} ${item.kind === 'directory' ? 'is-directory' : ''}" data-media-item="${esc(token)}" ${item.kind === 'directory' ? 'data-open-directory' : ''} tabindex="0">
                        <div class="lm-media-name">
                            <span class="lm-media-icon ${item.kind === 'video' ? 'is-video' : ''}"><i data-lucide="${item.kind === 'video' ? 'file-video-2' : 'folder'}"></i></span>
                            <span><strong title="${esc(item.name)}">${esc(item.name)}</strong><small title="${esc(note)}">${esc(note)}</small></span>
                        </div>
                        <span class="lm-media-cell" title="${esc(item.source_name)}">${esc(item.source_name)}</span>
                        <span class="lm-media-cell"><span class="lm-media-kind">${kindLabel}</span></span>
                        <span class="lm-media-cell">${esc(formatItemDate(item.modified_at))}</span>
                        <span class="lm-media-cell">${item.kind === 'video' ? esc(formatItemSize(item.size)) : '—'}</span>
                        <span class="lm-media-row-actions">${item.kind === 'directory' ? '<i class="lm-media-open-indicator" data-lucide="chevron-right"></i>' : ''}<button class="jump-btn lm-media-menu-btn" type="button" data-open-item-menu aria-label="打开 ${esc(item.name)} 操作菜单" title="更多操作"><i data-lucide="ellipsis"></i></button></span>
                    </article>`;
            }).join('')
            : `<div class="lm-empty-state">
                <div class="lm-empty-icon"><i data-lucide="${sources.length ? 'folder-open' : 'folder-plus'}"></i></div>
                <strong>${query ? '没有匹配的本地媒体条目' : mediaBrowse.sourceId ? '当前目录暂无媒体条目' : sources.length ? '暂无本地媒体条目' : '暂无媒体来源配置'}</strong>
                <p>${query ? '调整筛选关键词后重试。' : mediaBrowse.sourceId ? '可以返回上一级，或刷新后再次检查。' : sources.length ? '新下载内容会在刷新后显示。' : '先在「媒体来源」中添加来源并设置归档目标。'}</p>
            </div>`;
        const failures = mediaItemSources.filter((source) => source.error);
        const errorBox = $('lmMediaSourceErrors');
        errorBox.hidden = failures.length === 0;
        errorBox.textContent = failures.length
            ? failures.map((source) => `${source.name}：${source.error}`).join('；')
            : '';
        animateLocalCount('lmManualState', mediaItems.length, animate);
        icons(list);
        releaseHeight();
    }

    function loadAll(manual = false, {includeItems = false} = {}) {
        refreshQueued = true;
        queuedManualRefresh = queuedManualRefresh || manual;
        queuedItemRefresh = queuedItemRefresh || includeItems;
        if (refreshing) return refreshPromise;

        refreshing = true;
        let manualIndicatorVisible = false;
        refreshPromise = (async () => {
            let lastOutcome = null;
            const collectedResources = {};
            try {
                while (refreshQueued) {
                    const currentManual = queuedManualRefresh;
                    const shouldLoadItems = queuedItemRefresh;
                    refreshQueued = false;
                    queuedManualRefresh = false;
                    queuedItemRefresh = false;
                    if (initialLoadingTimer === null && !initialLoadingShownAt
                        && document.querySelector('.lm-tab-panel.active .lm-initial-loading')) {
                        armInitialLoading();
                    }
                    if (currentManual && !manualIndicatorVisible) {
                        manualIndicatorVisible = true;
                        setBusy($('lmRefreshBtn'), true, '刷新中');
                        document.querySelector('.lm-page')?.setAttribute('aria-busy', 'true');
                    }

                    const itemRequestSerial = mediaBrowseRequestSerial;
                    const names = shouldLoadItems ? ['sources', 'tasks', 'items'] : ['sources', 'tasks'];
                    const settled = await Promise.allSettled([
                        api('/api/local-media/sources'),
                        loadTaskPages(),
                        ...(shouldLoadItems ? [api(mediaItemsUrl())] : []),
                    ]);
                    const resources = {};
                    names.forEach((name, index) => {
                        const result = settled[index];
                        resources[name] = result.status === 'fulfilled'
                            ? {ok: true, applied: false}
                            : {ok: false, applied: false, error: result.reason instanceof Error
                                ? result.reason : new Error(String(result.reason || '请求失败'))};
                    });
                    if (!shouldLoadItems) resources.items = {ok: true, applied: false, requested: false};

                    const sourceResult = settled[0];
                    if (sourceResult.status === 'fulfilled') {
                        if (Array.isArray(sourceResult.value?.sources)) {
                            sources = sourceResult.value.sources;
                            loadedResources.sources = true;
                            resources.sources.applied = true;
                        } else {
                            resources.sources.ok = false;
                            resources.sources.error = new Error('媒体来源响应结构无效');
                        }
                    }
                    const taskResult = settled[1];
                    if (taskResult.status === 'fulfilled') {
                        if (Array.isArray(taskResult.value?.tasks)) {
                            tasks = taskResult.value.tasks;
                            loadedResources.tasks = true;
                            resources.tasks.applied = true;
                        } else {
                            resources.tasks.ok = false;
                            resources.tasks.error = new Error('整理日志响应结构无效');
                        }
                    }
                    if (shouldLoadItems) {
                        const itemResult = settled[2];
                        if (itemResult.status === 'fulfilled') {
                            if (!Array.isArray(itemResult.value?.items)) {
                                resources.items.ok = false;
                                resources.items.error = new Error('本地媒体条目响应结构无效');
                            } else if (itemRequestSerial === mediaBrowseRequestSerial) {
                                applyMediaItemData(itemResult.value);
                                loadedResources.items = true;
                                resources.items.applied = true;
                            } else {
                                resources.items.ok = false;
                                resources.items.stale = true;
                                resources.items.error = new Error('浏览位置已变化，本次条目结果未应用');
                            }
                        }
                    }

                    await settleInitialLoading();
                    const firstLoad = !hasLoadedLocalMedia;
                    const animate = firstLoad || currentManual;
                    if (resources.sources.applied) renderSources(false, animate);
                    else if (!loadedResources.sources) {
                        renderInitialResourceFailure('sources', resources.sources.error?.message);
                    }
                    if (resources.tasks.applied) renderTasks(false, animate);
                    else if (!loadedResources.tasks) {
                        renderInitialResourceFailure('tasks', resources.tasks.error?.message);
                    }
                    if (resources.items.applied) renderMediaItems(false, animate);
                    else if (shouldLoadItems && !resources.items.ok && !loadedResources.items) {
                        renderInitialResourceFailure('items', resources.items.error?.message);
                    }

                    hasLoadedLocalMedia = Object.values(loadedResources).some(Boolean);
                    names.forEach((name) => { collectedResources[name] = resources[name]; });
                    const outcomeNames = Object.keys(collectedResources);
                    const outcomeResources = {...resources, ...collectedResources};
                    const errors = outcomeNames
                        .map((name) => outcomeResources[name])
                        .filter((result) => !result.ok)
                        .map((result) => result.error);
                    const refreshError = errors.length
                        ? new Error(errors.map((error) => error.message).join('；'))
                        : null;
                    setRefreshFailure(refreshError);
                    lastOutcome = {
                        ok: errors.length === 0,
                        partial: errors.length > 0 && errors.length < outcomeNames.length,
                        resources: outcomeResources,
                        errors,
                    };
                    if (currentManual && window.appAlert) {
                        if (lastOutcome.ok) {
                            appAlert({type: 'success', title: '已刷新', message: '媒体来源、整理日志和本地条目已更新。'});
                        } else if (lastOutcome.partial) {
                            appAlert({type: 'warning', title: '部分刷新完成', message: `${refreshError.message}；已保留未更新区域的原有数据。`});
                        } else {
                            appAlert({type: 'error', title: '读取失败', message: refreshError.message});
                        }
                    }
                }
                return lastOutcome;
            } finally {
                refreshing = false;
                if (manualIndicatorVisible) {
                    setBusy($('lmRefreshBtn'), false, '刷新');
                    document.querySelector('.lm-page')?.removeAttribute('aria-busy');
                }
            }
        })();
        return refreshPromise;
    }

    function openLocalDirectoryPicker(input, trigger, title) {
        if (!window.openGuangYaDirectoryPicker) return;

        window.openGuangYaDirectoryPicker({
            modalId: 'localMediaDirModal',
            title,
            trigger,
            rootId: '__roots__',
            rootName: '容器目录',
            allowRoot: false,
            preserveWhileLoading: true,
            fetchDirectory: async (path, {signal} = {}) => {
                const query = new URLSearchParams({path});
                const data = await api(`/api/local-media/directories?${query}`, {signal});
                return data.directories || [];
            },
            onSelect: (directory) => {
                const path = directory.id.trim();
                if (!path.startsWith('/') || path.startsWith('//')) return false;
                input.value = path;
                input.dispatchEvent(new Event('input', {bubbles: true}));
                input.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            },
        });
    }

    const archiveModes = [...document.querySelectorAll('[name="lmArchiveMode"]')];
    let originalArchiveTargets = [];
    let originalArchiveMode = '';
    let categoryLocation = '';
    let sourceAutomaticValue = 'true';
    const sourceModal = window.createAppModal ? window.createAppModal($('lmSourceModal'), {
        onRequestClose: () => {
            if (!$('lmSaveSourceBtn').disabled) closeSource();
        },
    }) : null;
    const taskDetailModal = window.createAppModal ? window.createAppModal($('lmTaskDetailModal')) : null;
    const scrapeLifecycle = window.createAppModal($('lmScrapeModal'), {
        onRequestClose: closeScrape,
    });
    const scrapeModal = {
        open(trigger = null) {
            document.body.classList.add('lm-scrape-open');
            scrapeLifecycle.open(trigger, {initialFocus: $('lmScrapeCloseBtn')});
        },
        close() {
            document.body.classList.remove('lm-scrape-open');
            scrapeLifecycle.close();
        },
    };

    const positionControls = window.MediaScrapePosition.create({
        root: $('lmScrapeModal'),
        isSingleFile: () => inspection?.selected_kind === 'file',
        elements: {
            fields: $('lmScrapeEpisodeFields'), seasonField: $('lmScrapeSeasonField'),
            episodeField: $('lmScrapeEpisodeField'), season: $('lmScrapeSeason'),
            episode: $('lmScrapeEpisode'), numbering: $('lmScrapeNumbering'),
        },
    });

    function resolvedScrapeMediaType() {
        if (activeNsfwSource()) return 'movie';
        const selected = $('lmMediaType').value;
        return selected === 'auto' ? (inspection?.media_type || 'auto') : selected;
    }

    function activeSource() {
        return sources.find((entry) => Number(entry.id) === Number(activeMediaItem?.source_id));
    }

    function activeNsfwSource() {
        return activeSource()?.media_type === 'nsfw';
    }

    function syncScrapeControls() {
        const nsfwOnly = activeNsfwSource();
        const mustReinspect = Boolean(repreviewSelection);
        if (nsfwOnly) $('lmMediaType').value = 'movie';
        $('lmMediaType').disabled = nsfwOnly || mustReinspect;
        if ($('lmScrapeExternalBtn')) $('lmScrapeExternalBtn').disabled = nsfwOnly || mustReinspect;
        setBusy($('lmSearchBtn'), nsfwOnly || mustReinspect, '搜索');
        for (const id of ['lmSearchQuery', 'lmScrapeSeason', 'lmScrapeEpisode', 'lmScrapeNumbering']) {
            $(id).disabled = mustReinspect;
        }
        setPreviewControlsBusy(false);
        const candidateTitle = $('lmCandidateTitle');
        if (candidateTitle) candidateTitle.textContent = nsfwOnly ? 'MetaTube 精确识别' : '媒体候选';
        const query = $('lmSearchQuery');
        if (query) query.placeholder = nsfwOnly
            ? 'MetaTube 将从文件名或目录中提取番号'
            : '输入片名或剧名';
    }

    function syncScrapePosition() {
        positionControls.sync(resolvedScrapeMediaType());
    }

    function setScrapeMobilePane(pane) {
        const dialog = $('lmScrapeModal')?.querySelector('.lm-scrape-dialog');
        if (!dialog) return;
        const normalized = pane === 'preview' ? 'preview' : 'candidates';
        dialog.dataset.mobilePane = normalized;
        $('lmScrapeModal').querySelectorAll('[data-scrape-mobile-pane]').forEach((button) => {
            const active = button.dataset.scrapeMobilePane === normalized;
            button.classList.toggle('is-active', active);
            button.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
    }

    async function openTaskDetail(taskId, trigger = null) {
        const requestSerial = ++taskDetailRequestSerial;
        const task = tasks.find((item) => String(item.id) === String(taskId));
        $('lmTaskDetailTitle').textContent = taskDisplayName(task) || `整理日志 #${taskId}`;
        $('lmTaskDetailSubtitle').textContent = `${task?.source_name || '本地媒体'} · 正在读取完整记录`;
        $('lmTaskDetailBody').innerHTML = '<div class="lm-task-detail-loading"><i data-lucide="loader-circle"></i><span>正在读取日志详情…</span></div>';
        if (taskDetailModal) taskDetailModal.open(trigger);
        else $('lmTaskDetailModal').hidden = false;
        icons($('lmTaskDetailModal'));
        try {
            const [data] = await Promise.all([
                api(`/api/local-media/tasks/${taskId}`),
                new Promise((resolve) => window.setTimeout(resolve, 320)),
            ]);
            if (requestSerial !== taskDetailRequestSerial) return;
            renderTaskDetail(data);
        } catch (error) {
            if (requestSerial !== taskDetailRequestSerial) return;
            $('lmTaskDetailBody').innerHTML = `<div class="lm-task-detail-error"><i data-lucide="circle-alert"></i><strong>详情读取失败</strong><span>${esc(error.message)}</span></div>`;
            icons($('lmTaskDetailBody'));
        }
    }

    async function clearSelectedTasks() {
        const ids = [...selectedTaskIds];
        if (!ids.length) return;
        const ok = await appConfirm({
            title: '清除选中的整理日志',
            message: `将清除 ${ids.length} 条已选日志。运行中、仍待确认或需核对 qB 移除的记录会保留。媒体文件不会受影响。`,
            confirmText: '清除日志',
            danger: true,
        });
        if (!ok) return;
        const button = $('lmClearTasksBtn');
        setBusy(button, true, '清除中');
        let deleted = 0, skipped = 0, skippedQb = 0, processed = 0;
        try {
            for (let offset = 0; offset < ids.length; offset += 500) {
                const batch = ids.slice(offset, offset + 500);
                const result = await api('/api/local-media/tasks', {
                    method: 'DELETE',
                    body: JSON.stringify({confirm: 'CLEAR', ids: batch}),
                });
                deleted += Number(result.deleted || 0);
                skipped += Number(result.skipped_busy || 0);
                skippedQb += Number(result.skipped_qb_retirement || 0);
                processed += batch.length;
                batch.forEach((id) => selectedTaskIds.delete(id));
            }
            await loadAll();
            appAlert({
                type: skipped ? 'warning' : 'success',
                title: skipped ? '日志已部分清除' : '整理日志已清除',
                message: `已清除 ${deleted} 条${skipped ? `，保留 ${skipped} 条仍需处理或核对的记录` : ''}。${skippedQb ? `其中 ${skippedQb} 条需先核对 qB 种子移除。` : ''}媒体文件未受影响。`,
            });
        } catch (error) {
            await loadAll();
            appAlert({
                type: 'error', title: processed ? '日志未全部清除' : '清除失败',
                message: `${error.message}。已确认清除 ${deleted} 条、保留 ${skipped} 条；其余请求未确认完成，未自动重试。剩余可清除记录仍保持选中。`,
            });
        } finally {
            setBusy(button, false, '清除选中');
            updateTaskSelectionState();
        }
    }

    function sourcePathKey(path) {
        const value = path.trim();
        if (value.startsWith('//')) return value;
        return value.replace(/\/+$/, '') || (value ? '/' : '');
    }

    function archiveTargetLabel(category) {
        return category === 'default' ? '总库按分类' : (categoryLabels[category] || category);
    }

    function savedArchiveMode(root, targets) {
        if (targets.length !== 1) return '';
        const target = targets[0];
        if (sourcePathKey(target.path) === sourcePathKey(root)) return 'in-place';
        return target.category === 'default' ? 'library' : 'category';
    }

    function inferArchiveCategory(path) {
        const name = sourcePathKey(path).split('/').pop().toLowerCase().replace(/[-_]+/g, ' ');
        return Object.keys(archiveFolderNames).find((category) => archiveFolderNames[category].includes(name)) || '';
    }

    function sourceArchiveDraft() {
        const mode = archiveModes.find((radio) => radio.checked)?.value || '';
        const path = $(mode === 'in-place' ? 'lmLocalRoot' : 'lmSourceArchivePath').value.trim();
        const category = mode === 'library' ? 'default' : $('lmSourceArchiveCategory').value;
        return {mode, path, category};
    }

    function sameArchiveTarget(old, draft) {
        return old.category === draft.category && sourcePathKey(old.path) === sourcePathKey(draft.path);
    }

    function sourceArchiveChanged(draft) {
        return Boolean(draft.mode) && (
            originalArchiveTargets.length !== 1 || !sameArchiveTarget(originalArchiveTargets[0], draft)
        );
    }

    function updateSourceArchive() {
        const {mode, path} = sourceArchiveDraft();
        const inPlace = mode === 'in-place';
        const external = mode === 'library' || mode === 'category';
        const pickCategory = mode === 'category' || inPlace;
        const pathInput = $('lmSourceArchivePath');
        const categoryInput = $('lmSourceArchiveCategory');
        const qbInput = $('lmSourceEnabled');
        $('lmSourceArchiveFields').hidden = !mode;
        $('lmSourceArchiveDirectory').hidden = !external;
        $('lmSourceArchiveCategoryField').hidden = !pickCategory;
        pathInput.disabled = !external;
        categoryInput.disabled = !pickCategory;
        $('lmArchiveAllCategories').hidden = $('lmArchiveAllCategories').disabled = !inPlace;
        if (qbInput.disabled !== inPlace) {
            if (inPlace) sourceAutomaticValue = qbInput.value;
            qbInput.value = inPlace ? 'false' : sourceAutomaticValue;
            qbInput.disabled = inPlace;
        }

        const location = `${mode}:${sourcePathKey(path)}`;
        if (pickCategory && categoryLocation !== location) {
            const original = originalArchiveMode === mode ? originalArchiveTargets[0] : null;
            const wasConfiguredHere = original && sourcePathKey(original.path) === sourcePathKey(path);
            categoryInput.value = wasConfiguredHere ? original.category : inferArchiveCategory(path) || (inPlace ? 'default' : '');
        }
        categoryLocation = location;
        const draft = sourceArchiveDraft();
        const changed = sourceArchiveChanged(draft);
        const count = originalArchiveTargets.length;
        const sameAsSource = external && path && sourcePathKey(path) === sourcePathKey($('lmLocalRoot').value);
        const pathError = sameAsSource ? '该目录与来源相同，请选择「手动原地」。' : '';
        pathInput.setCustomValidity(pathError);

        $('lmSourceArchivePreviewTitle').textContent = mode ? '归档路径预览' : '当前归档目标';
        $('lmSourceArchiveExisting').hidden = Boolean(mode) || count < 2;
        const preview = $('lmSourceArchivePreviewPath');
        preview.hidden = !mode && count > 1;
        if (!mode) preview.textContent = '未配置归档目标';
        else if (!path) preview.textContent = inPlace ? '请选择来源目录' : '请选择归档目录';
        else if (!draft.category || pathError) preview.textContent = path;
        else preview.textContent = `${path.replace(/\/+$/, '')}/${draft.category === 'default' ? '〈分类〉/' : ''}〈作品目录〉`;

        const note = $('lmSourceArchiveNote');
        note.textContent = pathError || (inPlace
            ? (draft.category === 'default' ? '同名冲突会保留，需人工核对。' : '仅整理匹配分类的内容。同名冲突会保留，需人工核对。')
            : (pickCategory && path && !draft.category ? '请确认归档分类。' : ''));
        note.hidden = !note.textContent;

        const replacement = $('lmSourceArchiveReplaceNotice');
        replacement.hidden = !changed || !count;
        replacement.textContent = count ? `保存时将以此目标替换现有 ${count} 条归档映射。` : '';
        const reset = $('lmRestoreArchiveBtn');
        reset.hidden = !changed;
        const originalInPlaceMoved = originalArchiveMode === 'in-place'
            && sourcePathKey($('lmLocalRoot').value) !== sourcePathKey(originalArchiveTargets[0].path);
        reset.textContent = originalInPlaceMoved ? '恢复来源与目标' : (count ? '恢复原目标' : '清除待选目标');
    }

    function restoreSourceArchive() {
        const original = originalArchiveTargets[0];
        if (originalArchiveMode === 'in-place' && sourcePathKey($('lmLocalRoot').value) !== sourcePathKey(original.path)) {
            $('lmLocalRoot').value = original.path;
        }
        $('lmSourceArchivePath').value = originalArchiveMode && originalArchiveMode !== 'in-place' ? original.path : '';
        archiveModes.forEach((radio) => { radio.checked = radio.value === originalArchiveMode; });
        categoryLocation = '';
        updateSourceArchive();
    }

    function openSource(source = null, trigger = null) {
        $('lmSourceDialogTitle').textContent = source ? '编辑媒体来源' : '新增媒体来源';
        $('lmSourceId').value = source?.id || '';
        $('lmSourceMode').value = source?.mode || 'move';
        $('lmSourceName').value = source?.name || '';
        $('lmQbPrefix').value = source?.qb_path_prefix || '';
        $('lmLocalRoot').value = source?.local_root || '';
        $('lmSourceEnabled').disabled = false;
        $('lmSourceEnabled').value = (source?.enabled ?? true) ? 'true' : 'false';
        $('lmSourceMediaType').value = source?.media_type || 'auto';
        originalArchiveTargets = source?.targets || [];
        originalArchiveMode = savedArchiveMode($('lmLocalRoot').value, originalArchiveTargets);
        $('lmSourceArchiveExisting').innerHTML = originalArchiveTargets.map((target) => `
            <li><span>${esc(archiveTargetLabel(target.category))}</span><code>${esc(target.path)}</code></li>`
        ).join('');
        restoreSourceArchive();
        if (sourceModal) sourceModal.open(trigger);
        else $('lmSourceModal').hidden = false;
        $('lmSourceModal').querySelector('.lm-dialog-body').scrollTop = 0;
        icons($('lmSourceModal'));
    }

    function closeSource() {
        if (sourceModal) sourceModal.close();
        else $('lmSourceModal').hidden = true;
    }

    async function saveSource(event) {
        event.preventDefault();
        const button = $('lmSaveSourceBtn');
        if (button.disabled) return;
        const id = $('lmSourceId').value;
        const draft = sourceArchiveDraft();
        const payload = {
            name: $('lmSourceName').value.trim(),
            qb_path_prefix: $('lmQbPrefix').value.trim(),
            local_root: $('lmLocalRoot').value.trim(),
            enabled: draft.mode !== 'in-place' && $('lmSourceEnabled').value === 'true',
            media_type: $('lmSourceMediaType').value,
            mode: $('lmSourceMode').value || 'move',
        };
        if (sourceArchiveChanged(draft)) {
            const {category, path} = draft;
            if (originalArchiveTargets.length && !(await appConfirm({
                title: '替换归档目标',
                message: `将用「${archiveTargetLabel(category)} · ${path}」替换现有 ${originalArchiveTargets.length} 条归档映射。`,
                confirmText: '替换并保存',
                trigger: button,
            }))) return;
            payload.targets = [{category, path}];
        }
        setBusy(button, true, '保存中');
        try {
            await api(`/api/local-media/sources${id ? `/${id}` : ''}`, {
                method: id ? 'PUT' : 'POST',
                body: JSON.stringify(payload),
            });
            closeSource();
            await loadAll(false, {includeItems: true});
        } catch (error) {
            appAlert({type: 'error', title: '保存失败', message: error.message});
        } finally {
            setBusy(button, false, '保存来源');
        }
    }

    function resetScrapeWorkspace() {
        searchRequestSerial += 1;
        externalHintsRequestSerial += 1;
        invalidatePreview();
        inspection = null;
        inspectScrapeTarget = null;
        repreviewSelection = null;
        positionControls.reset();
        syncScrapePosition();
        setScrapeMobilePane('candidates');
        if ($('lmScrapeExternalHints')) {
            $('lmScrapeExternalHints').hidden = true;
            $('lmScrapeExternalHints').replaceChildren();
        }
        $('lmCandidateCount').textContent = '0 项';
        $('lmCandidates').innerHTML = activeNsfwSource()
            ? '<div class="lm-scrape-placeholder"><i data-lucide="shield-check"></i><strong>等待番号识别</strong><span>只接受 MetaTube 完全一致结果，不调用或回退 TMDB。</span></div>'
            : '<div class="lm-scrape-placeholder"><i data-lucide="scan-search"></i><strong>等待搜索</strong><span>检查完成后会在这里展示 TMDB 候选。</span></div>';
        $('lmScrapeDetail').innerHTML = '<div class="lm-scrape-placeholder"><i data-lucide="clapperboard"></i><strong>等待媒体识别</strong><span>选择候选或使用自动匹配后，将显示完整归档方案。</span></div>';
        $('lmScrapeStatus').textContent = '尚未选择';
        $('lmScrapeInspectionSummary').textContent = '等待检查';
        $('lmPlanSummary').textContent = '确认前不会写入媒体库';
        $('lmScrapeTarget').textContent = '目标路径将在识别后显示';
        $('lmScrapeTarget').removeAttribute('title');
        syncScrapeControls();
        icons($('lmScrapeModal'));
    }

    function showScrapeInspection(result) {
        inspection = result;
        $('lmScrapeInspectionSummary').textContent = `${result.video_count} 个视频 · ${result.file_count} 个扫描文件`;
    }

    function applyInspection(result) {
        showScrapeInspection(result);
        lastPreview = null;
        appliedPreviewContext = null;
        $('lmSearchQuery').value = inspection.suggested_query || inspection.selected_name || activeMediaItem?.name || '';
        syncScrapePosition();
        const nsfwOnly = activeNsfwSource();
        $('lmScrapeStatus').textContent = nsfwOnly ? '等待番号识别' : '等待匹配';
        $('lmCandidates').innerHTML = nsfwOnly
            ? '<div class="lm-scrape-placeholder"><i data-lucide="shield-check"></i><strong>成人番号专用来源</strong><span>只会按文件名或目录番号查询 MetaTube，不会调用 TMDB。</span></div>'
            : '<div class="lm-scrape-placeholder"><i data-lucide="scan-search"></i><strong>检查完成</strong><span>可以搜索 TMDB 候选，或直接使用自动匹配。</span></div>';
        $('lmScrapeDetail').innerHTML = '<div class="lm-scrape-placeholder"><i data-lucide="route"></i><strong>等待生成归档方案</strong><span>确认前不会移动、覆盖或清理任何文件。</span></div>';
        syncScrapeControls();
        icons($('lmScrapeModal'));
    }

    async function openScrapeForItem(item, {automatic = false, trigger = null} = {}) {
        if (!item?.organize_ready) {
            return appAlert({type: 'warning', title: '尚未配置归档映射', message: '请先在「媒体来源」中为该来源配置归档目标。'});
        }
        activeMediaItem = item;
        resetScrapeWorkspace();
        inspectScrapeTarget = () => api('/api/local-media/inspect', {
            method: 'POST',
            body: JSON.stringify({source_id: item.source_id, path: item.path}),
        });
        const source = sources.find((entry) => Number(entry.id) === Number(item.source_id));
        const inPlace = source && savedArchiveMode(source.local_root, source.targets || []) === 'in-place';
        $('lmMediaType').value = source?.media_type === 'nsfw' ? 'movie' : ['auto', 'movie', 'tv'].includes(source?.media_type)
            ? source.media_type : 'auto';
        syncScrapePosition();
        $('lmScrapeTitle').textContent = activeNsfwSource()
            ? '成人番号识别与归档'
            : (automatic ? '自动匹配' : '搜索刮削');
        $('lmScrapeItemPath').textContent = `${item.name} · ${item.source_name} / ${item.path}`;
        $('lmScrapeItemPath').title = `${item.source_name} / ${item.path}`;
        if (scrapeModal) scrapeModal.open(trigger);
        else $('lmScrapeModal').hidden = false;
        icons($('lmScrapeModal'));
        const requestSerial = ++inspectionRequestSerial;
        setInspectionControlsBusy(true, trigger);
        $('lmScrapeStatus').textContent = '正在检查';
        try {
            const result = await inspectScrapeTarget();
            if (requestSerial !== inspectionRequestSerial) return;
            applyInspection(result);
            if (activeNsfwSource()) {
                await preview();
            } else if (automatic) {
                const planned = await preview();
                if (!planned && !inPlace && requestSerial === inspectionRequestSerial) await search();
            } else {
                await search();
            }
        } catch (error) {
            if (requestSerial !== inspectionRequestSerial) return;
            $('lmScrapeStatus').textContent = '检查失败';
            $('lmScrapeDetail').innerHTML = `<div class="lm-scrape-placeholder"><i data-lucide="circle-alert"></i><strong>无法检查此条目</strong><span>${esc(error.message)}</span></div>`;
            setScrapeMobilePane('preview');
            icons($('lmScrapeDetail'));
            appAlert({type: 'error', title: '检查失败', message: error.message});
        } finally {
            if (requestSerial === inspectionRequestSerial) setInspectionControlsBusy(false);
        }
    }

    function closeScrape() {
        inspectionRequestSerial += 1;
        searchRequestSerial += 1;
        invalidatePreview();
        scrapeModal.close();
        activeMediaItem = null;
        inspection = null;
        inspectScrapeTarget = null;
        repreviewSelection = null;
    }

    $('lmScrapeModal').addEventListener('click', (event) => {
        const paneButton = event.target.closest('[data-scrape-mobile-pane]');
        if (paneButton) setScrapeMobilePane(paneButton.dataset.scrapeMobilePane);
    });

    async function beginTaskReview(taskId, button) {
        const task = tasks.find((item) => String(item.id) === String(taskId));
        const requestSerial = ++inspectionRequestSerial;
        setInspectionControlsBusy(true, button);
        setBusy(button, true, '读取中');
        const inspectTask = () => api(`/api/local-media/tasks/${taskId}/inspect`, {method: 'POST', body: '{}'});
        try {
            const result = await inspectTask();
            if (requestSerial !== inspectionRequestSerial) return;
            activeMediaItem = {
                source_id: result.source_id,
                source_name: task?.source_name || '本地媒体',
                name: result.primary_video_name || result.selected_name || taskDisplayName(task) || '待确认任务',
                path: task?.content_name || result.selected_name || '',
                organize_ready: true,
            };
            resetScrapeWorkspace();
            inspectScrapeTarget = inspectTask;
            $('lmScrapeTitle').textContent = '人工确认';
            $('lmScrapeItemPath').textContent = `${activeMediaItem.name} · ${activeMediaItem.source_name} / 待确认任务 #${taskId}`;
            $('lmScrapeItemPath').title = `${activeMediaItem.source_name} / 待确认任务 #${taskId}`;
            const source = sources.find((entry) => Number(entry.id) === Number(result.source_id));
            const reviewType = task?.media_type || source?.media_type || result.media_type || 'auto';
            $('lmMediaType').value = source?.media_type === 'nsfw' ? 'movie' : ['auto', 'movie', 'tv'].includes(reviewType)
                ? reviewType : 'auto';
            if (scrapeModal) scrapeModal.open(button);
            else $('lmScrapeModal').hidden = false;
            applyInspection(result);
            positionControls.reset({
                season: task?.season ?? result.parsed_season ?? null,
                episode: task?.episode ?? result.parsed_episode ?? null,
                numbering_mode: task?.numbering_mode || result.task_numbering_mode || 'auto',
            });
            syncScrapePosition();
            if (activeNsfwSource()) await preview();
            else await search();
        } catch (error) {
            if (requestSerial === inspectionRequestSerial) appAlert({type: 'error', title: '无法进入人工确认', message: error.message});
        } finally {
            if (requestSerial === inspectionRequestSerial) {
                setBusy(button, false, '人工确认');
                setInspectionControlsBusy(false);
            }
        }
    }

    async function search() {
        if (!inspection) return false;
        if (activeNsfwSource()) {
            return preview();
        }
        const query = $('lmSearchQuery').value.trim();
        if (!query) {
            appAlert({type: 'warning', title: '请输入搜索名称', message: '搜索名称不能为空。'});
            return false;
        }
        setScrapeMobilePane('candidates');
        const requestSerial = ++searchRequestSerial;
        const inspectionId = inspection.inspection_id;
        setBusy($('lmSearchBtn'), true, '搜索中');
        $('lmScrapeStatus').textContent = '正在搜索';
        try {
            const data = await api('/api/local-media/search', {
                method: 'POST',
                body: JSON.stringify({
                    query,
                    media_type: $('lmMediaType').value,
                    inspection_id: inspectionId,
                }),
            });
            if (requestSerial !== searchRequestSerial || inspection?.inspection_id !== inspectionId) return false;
            const candidates = data.candidates || [];
            $('lmCandidates').innerHTML = candidates.length
                ? candidates.map((candidate, index) => {
                    const candidateType = candidate.media_type === 'tv' ? '剧集' : '电影';
                    const candidateIcon = candidate.media_type === 'tv' ? 'circle-play' : 'clapperboard';
                    const score = (Number(candidate.score) || 0).toFixed(0);
                    return `
                    <button type="button" class="lm-candidate" data-candidate="${index}">
                        <span class="lm-candidate-main">
                            <span class="lm-candidate-mark"><i data-lucide="${candidateIcon}"></i></span>
                            <span class="lm-candidate-copy">
                                <strong>${esc(candidate.title)}${candidate.year ? ` <em>${esc(candidate.year)}</em>` : ''}</strong>
                                <span><b>${candidateType}</b><span>TMDB ${esc(candidate.tmdb_id)}</span></span>
                            </span>
                        </span>
                        <span class="lm-candidate-score">${score}%</span>
                        <span class="lm-candidate-state" aria-hidden="true">
                            <i class="lm-candidate-arrow" data-lucide="chevron-right"></i>
                            <i class="lm-candidate-check" data-lucide="check"></i>
                        </span>
                    </button>`;
                }).join('')
                : '<div class="lm-scrape-placeholder"><i data-lucide="search-x"></i><strong>没有搜索到候选</strong><span>可以调整名称或媒体类型后重试。</span></div>';
            $('lmCandidates')._items = candidates;
            $('lmCandidateCount').textContent = `${candidates.length} 项`;
            $('lmScrapeStatus').textContent = candidates.length ? '请选择候选' : '暂无候选';
            icons($('lmCandidates'));
            return candidates.length > 0;
        } catch (error) {
            if (requestSerial === searchRequestSerial && inspection?.inspection_id === inspectionId) {
                $('lmScrapeStatus').textContent = '搜索失败';
                appAlert({type: 'error', title: '搜索失败', message: error.message});
            }
            return false;
        } finally {
            if (requestSerial === searchRequestSerial) setBusy($('lmSearchBtn'), false, '搜索');
        }
    }

    async function loadExternalHints() {
        if (!inspection) return;
        if (activeNsfwSource()) {
            return appAlert({
                type: 'info',
                title: '成人番号专用来源',
                message: '该来源只使用 MetaTube 精确番号识别，不调用豆瓣、BGM 或 TMDB。',
            });
        }
        const query = $('lmSearchQuery').value.trim();
        if (!query) {
            return appAlert({type: 'warning', title: '请输入搜索名称', message: '外部线索搜索名称不能为空。'});
        }
        const container = $('lmScrapeExternalHints');
        const requestSerial = ++externalHintsRequestSerial;
        const inspectionId = inspection.inspection_id;
        setBusy($('lmScrapeExternalBtn'), true, '查询中');
        try {
            const data = await api('/api/local-media/external-hints', {
                method: 'POST',
                body: JSON.stringify({
                    inspection_id: inspectionId,
                    query,
                    media_type: $('lmMediaType').value,
                }),
            });
            if (
                requestSerial !== externalHintsRequestSerial
                || inspection?.inspection_id !== inspectionId
            ) return;
            const items = data.items || [];
            const errors = data.errors || [];
            container.hidden = false;
            container.innerHTML = `
                <div class="lm-scrape-external-head"><strong>豆瓣 / BGM 线索</strong><small>${items.length} 项</small></div>
                ${items.map((item, index) => `
                    <button type="button" data-external-hint="${index}">
                        <strong>${esc(item.title || item.original_title || '未命名')}</strong>
                        <span>${esc(item.provider || 'external')} · ${esc(item.media_type || '')}${item.year ? ` · ${esc(item.year)}` : ''}</span>
                    </button>`).join('') || `<p>${esc(errors[0]?.message || '没有找到可用外部线索。')}</p>`}
                <small>${esc(data.advisory || '外部资料仅作为搜索线索，最终仍由 TMDB 确认。')}</small>`;
            container._items = items;
            icons(container);
        } catch (error) {
            if (
                requestSerial === externalHintsRequestSerial
                && inspection?.inspection_id === inspectionId
            ) {
                appAlert({type: 'error', title: '外部线索查询失败', message: error.message});
            }
        } finally {
            if (requestSerial === externalHintsRequestSerial) {
                setBusy($('lmScrapeExternalBtn'), false, '豆瓣 / BGM 线索');
            }
        }
    }

    function splitPathSegments(path) {
        const raw = String(path || '').trim();
        let normalized = raw.replace(/\\/g, '/');
        let rootLabel = '';
        if (normalized.startsWith('//')) {
            const uncParts = normalized.slice(2).split('/').filter(Boolean);
            rootLabel = uncParts.length ? `\\\\${uncParts.shift()}` : '\\\\';
            normalized = uncParts.join('/');
        } else {
            const drive = normalized.match(/^([A-Za-z]:)(?:\/|$)/);
            if (drive) {
                rootLabel = drive[1];
                normalized = normalized.slice(drive[0].length);
            } else if (normalized.startsWith('/')) {
                rootLabel = '/';
                normalized = normalized.replace(/^\/+/, '');
            }
        }
        const parts = normalized.split('/').filter(Boolean);
        return rootLabel ? [rootLabel, ...parts] : parts;
    }

    function formatPathSegments(segments) {
        if (!segments.length) return '已配置媒体库';
        const [root, ...rest] = segments;
        if (root === '/') return `/${rest.join('/')}` || '/';
        if (/^[A-Za-z]:$/.test(root)) return `${root}/${rest.join('/')}`.replace(/\/$/, '');
        if (root.startsWith('\\\\')) return [root, ...rest].join('\\');
        return segments.join('/');
    }

    function normalizedComparablePath(path) {
        return String(path || '').trim().replace(/\\/g, '/').replace(/\/+$/, '').toLocaleLowerCase();
    }

    function splitPlanTargetPath(targetPath, targetName) {
        const raw = String(targetPath || '').trim();
        const parts = splitPathSegments(raw);
        let filename = String(targetName || '').trim();
        const lastPart = parts[parts.length - 1] || '';
        if (!filename) filename = lastPart || '未命名文件';
        if (lastPart && lastPart === filename) parts.pop();
        return {directories: parts, filename};
    }

    function commonPathPrefix(paths) {
        if (!paths.length) return [];
        const prefix = [...paths[0]];
        for (const parts of paths.slice(1)) {
            let length = 0;
            while (length < prefix.length && length < parts.length
                && prefix[length].toLocaleLowerCase() === parts[length].toLocaleLowerCase()) {
                length += 1;
            }
            prefix.length = length;
        }
        return prefix;
    }

    function configuredPlanRoot(plans) {
        const source = sources.find((item) => Number(item.id) === Number(activeMediaItem?.source_id));
        const roots = (source?.targets || []).map((target) => target.path).filter(Boolean);
        const targets = plans.map((item) => normalizedComparablePath(item.target_path));
        return roots
            .filter((root) => {
                const normalizedRoot = normalizedComparablePath(root);
                return normalizedRoot && targets.every((target) => target === normalizedRoot || target.startsWith(`${normalizedRoot}/`));
            })
            .sort((left, right) => normalizedComparablePath(right).length - normalizedComparablePath(left).length)[0] || '';
    }

    function buildPlanTree(plans) {
        const parsedPlans = plans.map((item) => ({item, ...splitPlanTargetPath(item.target_path, item.target_name)}));
        const configuredRoot = configuredPlanRoot(plans);
        let rootSegments = configuredRoot ? splitPathSegments(configuredRoot) : commonPathPrefix(parsedPlans.map((entry) => entry.directories));
        if (!configuredRoot && rootSegments.length > 3) rootSegments = rootSegments.slice(0, -3);
        const groups = new Map();
        parsedPlans.forEach((entry) => {
            const relative = entry.directories.slice(rootSegments.length);
            const key = relative.join('\u0000');
            if (!groups.has(key)) groups.set(key, {directories: relative, plans: []});
            groups.get(key).plans.push(entry);
        });
        return {
            rootPath: configuredRoot || formatPathSegments(rootSegments),
            groups: [...groups.values()],
        };
    }

    function planActionMeta(action) {
        if (action === 'replace') return {label: '覆盖', className: 'is-replace'};
        if (action === 'skip') return {label: '保留', className: 'is-skip'};
        return {label: '移动', className: ''};
    }

    function planRoleIcon(role) {
        if (role === 'video') return 'file-video-2';
        if (role === 'subtitle') return 'captions';
        if (role === 'image') return 'image';
        return 'file';
    }

    function renderPlanTreeNode(node) {
        return node.groups.map((group) => {
            const directoryLabel = group.directories.length ? group.directories.join(' / ') : '直接写入目标根目录';
            const files = group.plans.map(({item, filename}) => {
                const action = planActionMeta(item.action);
                return `
                    <li class="lm-plan-timeline-file ${action.className}">
                        <span class="lm-plan-timeline-node"><i data-lucide="${planRoleIcon(item.role)}"></i></span>
                        <div class="lm-plan-tree-file-body">
                            <div class="lm-plan-tree-file-head"><strong>${esc(filename)}</strong><b>${action.label}</b></div>
                            <div class="lm-plan-tree-source"><span>来源</span><code>${esc(item.source_path || '—')}</code></div>
                            ${item.note ? `<small>${esc(item.note)}</small>` : ''}
                        </div>
                    </li>`;
            }).join('');
            return `
                <li class="lm-plan-timeline-directory">
                    <span class="lm-plan-timeline-node"><i data-lucide="folder"></i></span>
                    <div><strong>${esc(directoryLabel)}</strong><small>${group.plans.length} 个文件</small></div>
                </li>${files}`;
        }).join('');
    }

    function renderPlanTree(plans, cleanup) {
        const tree = buildPlanTree(plans);
        const cleanupRows = cleanup.map((item) => `
            <div class="lm-plan-row is-delete"><b>清理</b><span>${esc(item.name)} · ${esc(item.reason)}</span></div>`).join('');
        return `
            <section class="lm-plan-tree">
                <div class="lm-plan-tree-head">
                    <span><i data-lucide="folder-tree"></i></span>
                    <div><strong>目标根目录</strong><code>${esc(tree.rootPath)}</code></div>
                </div>
                <ol class="lm-plan-timeline">${renderPlanTreeNode(tree)}</ol>
            </section>
            ${cleanupRows ? `<section class="lm-plan-cleanup"><div class="lm-plan-cleanup-head"><i data-lucide="trash-2"></i><strong>整理后清理</strong><span>${cleanup.length} 项</span></div>${cleanupRows}</section>` : ''}`;
    }

    function renderPendingPlanReview(items) {
        if (!items.length) return '';
        return `<section class="lm-task-detail-notice lm-scrape-review-note">
            <i data-lucide="circle-alert"></i>
            <div><strong>待人工核对</strong>
                ${items.map((item) => `<span>${esc([item.source_name, item.reason].filter(Boolean).join(' · '))}</span>`).join('')}
            </div>
        </section>`;
    }

    function needsFreshScrapeInspection(message) {
        return message === '检查记录不存在或已过期'
            || message.startsWith('预览已失效')
            || message === '源文件在检查后发生变化，请重新检查';
    }

    function renderScrapeRepreview(reason) {
        setScrapeMobilePane('preview');
        $('lmScrapeStatus').textContent = '需要重新预览';
        $('lmPlanSummary').textContent = '请重新检查当前条目';
        $('lmScrapeTarget').textContent = '已保留媒体与季集设置';
        $('lmScrapeTarget').removeAttribute('title');
        $('lmScrapeDetail').innerHTML = `<section class="lm-task-detail-notice lm-scrape-review-note">
            <i data-lucide="circle-alert"></i>
            <div><strong>需要重新预览</strong><span>${esc(reason)}</span></div>
        </section>`;
        icons($('lmScrapeDetail'));
    }

    function requireScrapeRepreview(context, reason) {
        const {tmdbId, mediaType, season, episode, numberingMode} = context;
        repreviewSelection = {tmdbId, mediaType, season, episode, numberingMode};
        inspection = null;
        searchRequestSerial += 1;
        externalHintsRequestSerial += 1;
        invalidatePreview();
        syncScrapeControls();
        renderScrapeRepreview(reason);
        $('lmAutoPreviewBtn').focus({preventScroll: true});
    }

    async function repreview() {
        if (!repreviewSelection || !inspectScrapeTarget || $('lmAutoPreviewBtn').disabled) return;
        const selection = repreviewSelection;
        const requestSerial = ++inspectionRequestSerial;
        setScrapeMobilePane('preview');
        setPreviewControlsBusy(true);
        $('lmScrapeStatus').textContent = '正在重新检查';
        let result;
        try {
            result = await inspectScrapeTarget();
        } catch (error) {
            if (requestSerial === inspectionRequestSerial) {
                renderScrapeRepreview(error.message);
                setPreviewControlsBusy(false);
            }
            return;
        }
        if (requestSerial !== inspectionRequestSerial) return;
        showScrapeInspection(result);
        positionControls.reset({
            season: selection.season, episode: selection.episode, numbering_mode: selection.numberingMode,
        });
        await preview(null, selection);
        if (requestSerial === inspectionRequestSerial && repreviewSelection === selection) {
            repreviewSelection = null;
            syncScrapeControls();
        }
    }

    async function preview(candidate = null, selection = null) {
        if (!inspection) return false;
        setScrapeMobilePane('preview');
        const mediaType = selection?.mediaType || candidate?.media_type || resolvedScrapeMediaType();
        positionControls.sync(mediaType);
        try {
            if (!selection) {
                const position = positionControls.payload(mediaType, {singleFileRequiresDirty: false});
                selection = {
                    tmdbId: candidate?.tmdb_id || '',
                    mediaType,
                    season: position.season ?? null,
                    episode: position.episode ?? null,
                    numberingMode: position.numbering_mode || 'auto',
                };
            }
        } catch (error) {
            $('lmScrapeStatus').textContent = '预览参数无效';
            appAlert({type: 'warning', title: '季集参数无效', message: error.message});
            return false;
        }
        const requestSerial = ++previewRequestSerial;
        const context = Object.freeze({
            ...selection,
            inspectionId: inspection.inspection_id,
        });
        lastPreview = null;
        appliedPreviewContext = null;
        setBusy($('lmExecuteBtn'), true, '确认并开始整理');
        $('lmScrapeStatus').textContent = '正在生成计划';
        setPreviewControlsBusy(true);
        try {
            const previewResult = await api('/api/local-media/preview', {
                method: 'POST',
                body: JSON.stringify({
                    inspection_id: context.inspectionId,
                    tmdb_id: context.tmdbId,
                    media_type: context.mediaType,
                    season: context.season,
                    episode: context.episode,
                    numbering_mode: context.numberingMode,
                }),
            });
            if (requestSerial !== previewRequestSerial || inspection?.inspection_id !== context.inspectionId) return false;
            const pendingConfirmations = previewResult.pending_confirmations || [];
            const reviewNotice = renderPendingPlanReview(pendingConfirmations);
            if (previewResult.status !== 'planned') {
                $('lmScrapeStatus').textContent = '需要人工确认';
                $('lmPlanSummary').textContent = '待人工核对';
                $('lmScrapeTarget').textContent = '核对后可重新生成方案';
                $('lmScrapeTarget').removeAttribute('title');
                $('lmScrapeModal').querySelector('.lm-scrape-dialog')?.classList.remove('has-plan');
                $('lmScrapeDetail').innerHTML = reviewNotice || `<div class="lm-scrape-placeholder"><i data-lucide="circle-alert"></i><strong>需要人工核对</strong><span>${esc(previewResult.reason || (activeNsfwSource() ? '请检查文件名是否包含可识别番号。' : '请选择一个 TMDB 候选。'))}</span></div>`;
                icons($('lmScrapeDetail'));
                return false;
            }
            lastPreview = previewResult;
            const effectivePosition = previewResult.position_overrides || {};
            appliedPreviewContext = Object.freeze({
                ...context,
                season: effectivePosition.season ?? context.season,
                episode: effectivePosition.episode ?? context.episode,
                numberingMode: previewResult.numbering_mode || context.numberingMode,
            });
            const plans = previewResult.plans || [];
            const cleanup = previewResult.cleanup || [];
            const replacements = plans.filter((item) => item.action === 'replace').length;
            const skipped = plans.filter((item) => item.action === 'skip').length;
            const moves = plans.length - replacements - skipped;
            const actions = [
                moves && `${moves} 项移动`,
                replacements && `${replacements} 项覆盖`,
                skipped && `${skipped} 项保留`,
            ].filter(Boolean);
            const matched = previewResult.matches?.[0];
            const matchedMediaType = matched?.media_type || context.mediaType;
            const matchedMediaTypeLabel = matchedMediaType === 'tv' ? '剧集' : (matchedMediaType === 'movie' ? '电影' : matchedMediaType);
            const matchedProvider = String(matched?.provider || '').toLowerCase();
            const identityLabel = matchedProvider === 'metatube'
                ? `MetaTube ${matched?.external_id || '精确番号'}`
                : `TMDB ${matched?.tmdb_id || context.tmdbId || '自动'}`;
            const positionLabel = Number.isInteger(matched?.episode)
                ? ` · S${String(matched.season ?? 1).padStart(2, '0')}E${String(matched.episode).padStart(2, '0')}`
                : (Number.isInteger(appliedPreviewContext.season) ? ` · 第 ${appliedPreviewContext.season} 季` : '');
            $('lmPlanSummary').textContent = [
                ...actions,
                cleanup.length && `${cleanup.length} 项清理`,
                pendingConfirmations.length && `${pendingConfirmations.length} 组待确认`,
            ].filter(Boolean).join(' · ') || '没有文件操作';
            const primaryTargetPath = plans[0]?.target_path || '';
            $('lmScrapeTarget').textContent = primaryTargetPath ? `目标路径 ${primaryTargetPath}` : '请核对处理方案';
            $('lmScrapeTarget').title = primaryTargetPath;
            $('lmScrapeStatus').textContent = pendingConfirmations.length ? '仍需人工确认' : '计划已就绪';
            $('lmScrapeModal').querySelector('.lm-scrape-dialog')?.classList.add('has-plan');
            $('lmScrapeDetail').innerHTML = `
                <div class="lm-scrape-summary">
                    <div><strong>${esc(matched?.title || activeMediaItem?.name || '已识别')}</strong><span>${esc(matchedMediaTypeLabel)} · ${esc(identityLabel)}${positionLabel}</span></div>
                    <div><strong>${plans.length}</strong><span>媒体与伴随文件</span></div>
                    <div><strong>处理动作</strong><span>${actions.join(' · ') || '待核对'}</span></div>
                </div>
                ${reviewNotice}
                <div class="lm-plan-list">${renderPlanTree(plans, cleanup)}</div>`;
            if (pendingConfirmations.length) appliedPreviewContext = null;
            document.querySelectorAll('[data-candidate]').forEach((button) => button.classList.remove('is-selected'));
            if (context.tmdbId) {
                const candidates = $('lmCandidates')._items || [];
                const index = candidates.findIndex((item) => item.tmdb_id === context.tmdbId && item.media_type === context.mediaType);
                document.querySelector(`[data-candidate="${index}"]`)?.classList.add('is-selected');
            }
            icons($('lmScrapeDetail'));
            return true;
        } catch (error) {
            if (requestSerial === previewRequestSerial && inspection?.inspection_id === context.inspectionId) {
                if (needsFreshScrapeInspection(error.message) || repreviewSelection === selection) {
                    requireScrapeRepreview(context, error.message);
                } else {
                    $('lmScrapeStatus').textContent = '预览失败';
                    appAlert({type: 'error', title: '预览失败', message: error.message});
                }
            }
            return false;
        } finally {
            if (requestSerial === previewRequestSerial) {
                setPreviewControlsBusy(false);
                $('lmExecuteBtn').disabled = !appliedPreviewContext;
            }
        }
    }

    async function execute() {
        if (!inspection || !lastPreview || !appliedPreviewContext) return;
        const confirmedContext = appliedPreviewContext;
        const confirmedPreview = lastPreview;
        const ownsPreview = () => inspection?.inspection_id === confirmedContext.inspectionId
            && appliedPreviewContext === confirmedContext && lastPreview === confirmedPreview;
        if (!ownsPreview()) return;
        const mediaName = inspection.selected_name || activeMediaItem?.name || '所选媒体';
        const plans = confirmedPreview.plans || [];
        const replacements = plans.filter((item) => item.action === 'replace').length;
        const kept = plans.filter((item) => item.action === 'skip').length;
        const ok = await appConfirm({
            title: '执行本地媒体整理',
            message: `将按预览整理 ${plans.length - kept} 个文件${replacements ? `，其中 ${replacements} 个将覆盖现有文件` : ''}${kept ? `，保留 ${kept} 个文件` : ''}，并清理 ${confirmedPreview.cleanup?.length || 0} 个明确垃圾文件。`,
            confirmText: '开始整理',
        });
        if (!ok) return;
        if (!ownsPreview()) {
            return appAlert({type: 'warning', title: '计划已变化', message: '候选或执行计划已更新，请重新确认。'});
        }
        setBusy($('lmExecuteBtn'), true, '整理中');
        let result;
        let repreviewReason;
        try {
            result = await api('/api/local-media/execute', {
                method: 'POST',
                body: JSON.stringify({
                    inspection_id: confirmedContext.inspectionId,
                    preview_digest: confirmedPreview.preview_digest,
                }),
            });
            const reason = result.preview?.reason || result.reason || '请重新检查并核对归档方案。';
            if (result.repreview_required || result.status === 'requires_manual') repreviewReason = reason;
            if (!repreviewReason || !ownsPreview()) {
                window.showToast?.(`${mediaName}：${result.status === 'completed'
                    ? `整理完成，已移动 ${result.moved?.length || 0} 项，清理 ${result.deleted_junk?.length || 0} 项。`
                    : `任务已进入待确认：${reason}`}`,
                    result.status === 'completed' ? 'success' : 'warning', 6500);
            }
        } catch (error) {
            if (needsFreshScrapeInspection(error.message)) repreviewReason = error.message;
            if (!repreviewReason || !ownsPreview()) {
                window.showToast?.(`${mediaName}：整理失败，${error.message}`, 'error', 6500);
            }
        } finally {
            if (ownsPreview()) {
                if (result?.status === 'completed') closeScrape();
                else if (repreviewReason) requireScrapeRepreview(confirmedContext, repreviewReason);
                else setBusy($('lmExecuteBtn'), false, '确认并开始整理');
            }
        }
        if (result) await loadAll(false, {includeItems: true}).catch(error =>
            window.showToast?.(`${mediaName}：列表刷新失败，${error.message}`, 'warning', 6500));
    }

    function closeItemContextMenu({restoreFocus = false} = {}) {
        const returnFocus = activeContextTrigger;
        $('lmItemContextMenu').hidden = true;
        document.querySelector('.lm-media-row.is-context')?.classList.remove('is-context');
        activeContextItem = null;
        activeContextTrigger = null;
        itemContextMenuOpenedAt = 0;
        if (restoreFocus && returnFocus?.isConnected) returnFocus.focus({preventScroll: true});
    }

    function closeItemContextMenuAfterViewportChange(event) {
        const menu = $('lmItemContextMenu');
        // 菜单刚显示或聚焦时，部分 Chromium/WebView 会派发一次可信的
        // scroll/resize；仅忽略这次浏览器自身事件，后续真实视口变化仍关闭菜单。
        const isInitialBrowserEvent = event?.isTrusted
            && !menu.hidden
            && performance.now() - itemContextMenuOpenedAt < 160;
        if (isInitialBrowserEvent) return;
        closeItemContextMenu();
    }

    function openItemContextMenu(item, x, y, row) {
        closeItemContextMenu();
        activeContextItem = item;
        activeContextTrigger = row?.querySelector('[data-open-item-menu]') || row;
        row?.classList.add('is-context');
        const menu = $('lmItemContextMenu');
        menu.querySelectorAll('[data-item-action="search"], [data-item-action="auto"]').forEach((button) => {
            button.disabled = !item.organize_ready;
            button.title = item.organize_ready ? '' : '请先在媒体来源中配置归档目标';
        });
        const deleteButton = menu.querySelector('[data-item-action="delete"]');
        if (deleteButton) {
            deleteButton.disabled = !item.deletable || deleteConfirmationPending;
            deleteButton.title = item.deletable ? '' : (item.delete_disabled_reason || '仅来源根目录一级条目可移入回收区');
        }
        itemContextMenuOpenedAt = performance.now();
        menu.hidden = false;
        const rect = menu.getBoundingClientRect();
        const left = Math.max(8, Math.min(x, window.innerWidth - rect.width - 8));
        const top = Math.max(8, Math.min(y, window.innerHeight - rect.height - 8));
        menu.style.left = `${left}px`;
        menu.style.top = `${top}px`;
        menu.querySelector('button:not(:disabled)')?.focus({preventScroll: true});
    }

    async function deleteMediaItem(item, trigger) {
        if (!item.deletable || deleteConfirmationPending) return;
        deleteConfirmationPending = true;
        const payload = {source_id: item.source_id, path: item.path, identity: item.identity};
        try {
            if (item.kind === 'directory') {
                const preview = await api('/api/local-media/items/delete', {
                    method: 'POST',
                    body: JSON.stringify({...payload, preview_only: true}),
                });
                payload.identity = preview.identity;
            }
            const ok = await appConfirm({
                title: '删除本地媒体条目',
                message: `“${item.name}”将移入该来源内的 MediaFlux 回收区。正在下载或确认期间发生变化的条目将保留原位。`,
                confirmText: '移入回收区',
                danger: true,
                trigger,
            });
            if (!ok) return;
            await api('/api/local-media/items/delete', {
                method: 'POST',
                body: JSON.stringify(payload),
            });
            appAlert({type: 'success', title: '已移入回收区', message: `${item.name} 已从本地媒体条目中移除。`});
            await loadAll(false, {includeItems: true});
        } catch (error) {
            appAlert({type: 'error', title: '删除失败', message: error.message});
        } finally {
            deleteConfirmationPending = false;
            if (activeContextItem) {
                const button = $('lmItemContextMenu').querySelector('[data-item-action="delete"]');
                if (button) button.disabled = !activeContextItem.deletable;
            }
        }
    }

    async function refreshMediaItems() {
        const button = $('lmRefreshItemsBtn');
        setBusy(button, true, '刷新中');
        try {
            const outcome = await loadAll(false, {includeItems: true});
            const itemResult = outcome?.resources?.items;
            if (itemResult?.ok && itemResult.applied) {
                appAlert({type: 'success', title: '条目已刷新', message: `当前共 ${mediaItems.length} 个本地媒体条目。`});
            } else if (itemResult?.stale || itemResult?.requested === false) {
                appAlert({type: 'warning', title: '条目未更新', message: '浏览位置已变化，已保留当前条目，请再次刷新。'});
            } else {
                appAlert({
                    type: 'error',
                    title: '条目刷新失败',
                    message: `${itemResult?.error?.message || '无法读取本地媒体条目'}；已保留原有条目。`,
                });
            }
        } finally {
            setBusy(button, false, '刷新条目');
        }
    }

    let currentTab = 'tasks';

    function switchTab(tabName, updateUrl = true) {
        currentTab = ['tasks', 'sources', 'review', 'manual'].includes(tabName) ? tabName : 'tasks';
        document.querySelectorAll('.lm-tab-btn').forEach((btn) => {
            const active = btn.dataset.tabTarget === currentTab;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-selected', String(active));
            btn.tabIndex = active ? 0 : -1;
        });
        document.querySelectorAll('.lm-tab-panel').forEach((panel) => {
            const active = panel.dataset.tabPanel === currentTab;
            panel.classList.toggle('active', active);
            panel.hidden = !active;
        });
        document.querySelectorAll('[data-tab-action]').forEach((action) => {
            action.hidden = action.dataset.tabAction !== currentTab;
        });
        delete document.documentElement.dataset.localMediaInitialTab;
        if (updateUrl) {
            history.replaceState(null, '', `#${currentTab}`);
        }
        icons();
        armInitialLoading();
        if (currentTab === 'manual' && (hasLoadedLocalMedia || refreshing)) {
            loadAll(false, {includeItems: true});
        }
    }

    $('lmAddSourceBtn').addEventListener('click', (event) => openSource(null, event.currentTarget));
    $('lmAddSourceMobileBtn')?.addEventListener('click', (event) => openSource(null, event.currentTarget));
    document.querySelectorAll('.lm-tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => switchTab(btn.dataset.tabTarget));
    });
    $('lmSourceForm').addEventListener('submit', saveSource);
    archiveModes.forEach((radio) => radio.addEventListener('change', updateSourceArchive));
    $('lmLocalRoot').addEventListener('input', updateSourceArchive);
    $('lmSourceArchivePath').addEventListener('input', updateSourceArchive);
    $('lmSourceArchiveCategory').addEventListener('change', updateSourceArchive);
    $('lmRestoreArchiveBtn').addEventListener('click', () => {
        restoreSourceArchive();
        (archiveModes.find((radio) => radio.checked) || archiveModes[0]).focus();
    });
    $('lmRefreshBtn').addEventListener('click', () => loadAll(true, {includeItems: true}));
    $('lmTaskFilter').addEventListener('change', () => { taskDisplayLimit = 60; renderTasks(true, true); });
    $('lmTaskSearch').addEventListener('input', () => { taskDisplayLimit = 60; renderTasks(true, false); });
    $('lmTaskSelectAll').addEventListener('change', (event) => {
        filteredTasks().filter((task) => task.clearable).forEach((task) => {
            if (event.currentTarget.checked) selectedTaskIds.add(Number(task.id));
            else selectedTaskIds.delete(Number(task.id));
        });
        renderTasks(true, false);
    });
    $('lmTaskList').addEventListener('change', (event) => {
        const checkbox = event.target.closest('[data-task-select]');
        if (!checkbox) return;
        const taskId = Number(checkbox.dataset.taskSelect);
        if (checkbox.checked) selectedTaskIds.add(taskId);
        else selectedTaskIds.delete(taskId);
        checkbox.closest('[data-task-row]')?.classList.toggle('is-selected', checkbox.checked);
        updateTaskSelectionState();
    });
    $('lmClearTasksBtn').addEventListener('click', clearSelectedTasks);
    $('lmLoadMoreTasksBtn').addEventListener('click', () => { taskDisplayLimit += 60; renderTasks(true, true); });
    $('lmPickLocalRootBtn').addEventListener('click', (event) =>
        openLocalDirectoryPicker($('lmLocalRoot'), event.currentTarget, '选择来源目录'));
    $('lmPickArchivePathBtn').addEventListener('click', (event) =>
        openLocalDirectoryPicker($('lmSourceArchivePath'), event.currentTarget, '选择归档目录'));
    $('lmItemFilter').addEventListener('input', () => renderMediaItems(true, false));
    $('lmItemSourceFilter').addEventListener('change', () => renderMediaItems(true, false));
    $('lmRefreshItemsBtn').addEventListener('click', refreshMediaItems);
    $('lmSearchBtn').addEventListener('click', search);
    $('lmAutoPreviewBtn').addEventListener('click', () => repreviewSelection ? repreview() : preview());
    $('lmScrapeExternalBtn')?.addEventListener('click', loadExternalHints);
    $('lmScrapeExternalHints')?.addEventListener('click', (event) => {
        if (repreviewSelection) return;
        const button = event.target.closest('[data-external-hint]');
        if (!button) return;
        const item = $('lmScrapeExternalHints')._items?.[Number(button.dataset.externalHint)];
        if (!item) return;
        $('lmSearchQuery').value = item.title || item.original_title || $('lmSearchQuery').value;
        if (['movie', 'tv'].includes(item.media_type)) $('lmMediaType').value = item.media_type;
        syncScrapePosition();
        invalidatePreview();
        search();
    });
    $('lmSearchQuery').addEventListener('keydown', (event) => {
        if (event.key === 'Enter') { event.preventDefault(); search(); }
    });
    $('lmMediaType').addEventListener('change', () => {
        syncScrapePosition();
        invalidatePreview();
    });
    $('lmScrapeSeason').addEventListener('input', invalidatePreview);
    $('lmScrapeEpisode').addEventListener('input', invalidatePreview);
    $('lmScrapeNumbering')?.addEventListener('change', invalidatePreview);
    $('lmScrapeCloseBtn').addEventListener('click', closeScrape);
    $('lmScrapeCancelBtn').addEventListener('click', closeScrape);
    $('lmExecuteBtn').addEventListener('click', execute);



    document.addEventListener('click', async (event) => {
        const itemMenuButton = event.target.closest('[data-open-item-menu]');
        if (itemMenuButton) {
            const row = itemMenuButton.closest('[data-media-item]');
            const item = mediaItemMap.get(row?.dataset.mediaItem || '');
            if (item) {
                const rect = itemMenuButton.getBoundingClientRect();
                openItemContextMenu(item, rect.right - 226, rect.bottom + 5, row);
            }
            return;
        }
        if (!event.target.closest('#lmItemContextMenu')) closeItemContextMenu();

        const breadcrumbButton = event.target.closest('[data-media-breadcrumb]');
        if (breadcrumbButton) {
            const crumb = mediaBrowse.breadcrumbs[Number(breadcrumbButton.dataset.mediaBreadcrumb)];
            if (crumb) await loadMediaDirectory(mediaBrowse.sourceId, crumb.path);
            return;
        }

        const browseHome = event.target.closest('#lmMediaBrowseHome');
        if (browseHome) {
            if (!browseHome.disabled) await loadMediaDirectory();
            return;
        }

        const browseUp = event.target.closest('#lmMediaBrowseUp');
        if (browseUp) {
            if (!browseUp.disabled && mediaBrowse.parentPath) {
                await loadMediaDirectory(mediaBrowse.sourceId, mediaBrowse.parentPath);
            }
            return;
        }

        const directoryRow = event.target.closest('[data-open-directory]');
        if (directoryRow) {
            const item = mediaItemMap.get(directoryRow.dataset.mediaItem || '');
            if (item?.kind === 'directory') await loadMediaDirectory(item.source_id, item.path);
            return;
        }

        const edit = event.target.closest('[data-edit-source]');
        if (edit) {
            openSource(sources.find((source) => source.id === Number(edit.dataset.editSource)), edit);
            return;
        }

        const remove = event.target.closest('[data-delete-source]');
        if (remove) {
            if (remove.disabled) return;
            const ok = await appConfirm({
                title: '删除媒体来源',
                message: '仅删除来源配置，不删除磁盘中的任何文件。',
                confirmText: '删除来源',
                danger: true,
            });
            if (!ok) return;
            setBusy(remove, true, '删除中');
            try {
                await api(`/api/local-media/sources/${remove.dataset.deleteSource}`, {method: 'DELETE'});
                await loadAll(false, {includeItems: true});
            } catch (error) {
                appAlert({type: 'error', title: '删除失败', message: error.message});
            } finally {
                setBusy(remove, false, '删除');
            }
            return;
        }

        const candidateButton = event.target.closest('[data-candidate]');
        if (candidateButton) {
            if (candidateButton.disabled) return;
            document.querySelectorAll('[data-candidate]').forEach((button) => button.classList.remove('is-selected'));
            candidateButton.classList.add('is-selected');
            await preview($('lmCandidates')._items[Number(candidateButton.dataset.candidate)]);
            return;
        }

        const reviewTask = event.target.closest('[data-review-task]');
        if (reviewTask) {
            if (reviewTask.disabled) return;
            await beginTaskReview(reviewTask.dataset.reviewTask, reviewTask);
            return;
        }

        const taskDetail = event.target.closest('[data-task-detail]');
        if (taskDetail) {
            await openTaskDetail(taskDetail.dataset.taskDetail, taskDetail);
            return;
        }

        const retry = event.target.closest('[data-retry], [data-retry-qb-removal]');
        if (retry) {
            if (retry.disabled) return;
            const taskId = retry.dataset.retryQbRemoval || retry.dataset.retry;
            const qbRemoval = Boolean(retry.dataset.retryQbRemoval);
            const task = tasks.find((item) => String(item.id) === taskId);
            const interruptedWrite = Boolean(task?.interrupted_write);
            const retryLabel = qbRemoval ? '重试移除种子' : interruptedWrite ? '核验重试' : '重试';
            retry.disabled = true;
            try {
                if (qbRemoval) {
                    const confirmed = await appConfirm({
                        trigger: retry,
                        title: '重试移除 qB 种子',
                        message: '将核对原归档和 qB 种子。仅移除种子任务，保留文件。',
                        confirmText: '移除种子',
                    });
                    if (!confirmed) return;
                } else if (interruptedWrite) {
                    const confirmed = await appConfirm({
                        trigger: retry,
                        title: '核验中断写入后重试',
                        message: '请先通过“详情”核对来源文件、归档目标、操作步骤及 qB 状态。仅在来源文件可重新整理时重试；已经完成的移动不会自动回退。',
                        confirmText: '已核验，重新排队',
                        danger: true,
                        verifyText: 'RETRY',
                        verifyLabel: '核验文件及 qB 状态后，输入 RETRY',
                    });
                    if (!confirmed) return;
                }
                setBusy(retry, true, retryLabel);
                const result = await api(`/api/local-media/tasks/${taskId}/${qbRemoval ? 'retry-qb-removal' : 'retry'}`, {
                    method: 'POST',
                    body: JSON.stringify(interruptedWrite ? {confirm_interrupted_write: true} : {}),
                });
                await loadAll();
                if (qbRemoval && result.qb_removed === false) {
                    appAlert({type: 'warning', title: 'qB 移除结果待核对',
                        message: '移除请求已受理，暂未确认种子已离开列表。文件已归档，请稍后核对。'});
                }
            } catch (error) {
                appAlert({type: 'error', title: '重试失败', message: error.message});
            } finally {
                setBusy(retry, false, retryLabel);
            }
        }
    });

    $('lmMediaItems').addEventListener('contextmenu', (event) => {
        const row = event.target.closest('[data-media-item]');
        const item = mediaItemMap.get(row?.dataset.mediaItem || '');
        if (!item) return;
        event.preventDefault();
        openItemContextMenu(item, event.clientX, event.clientY, row);
    });

    $('lmMediaItems').addEventListener('keydown', async (event) => {
        if (!['Enter', ' '].includes(event.key) || event.target.closest('button')) return;
        const row = event.target.closest('[data-open-directory]');
        const item = mediaItemMap.get(row?.dataset.mediaItem || '');
        if (!item || item.kind !== 'directory') return;
        event.preventDefault();
        await loadMediaDirectory(item.source_id, item.path);
    });

    $('lmItemContextMenu').addEventListener('click', async (event) => {
        const button = event.target.closest('[data-item-action]');
        if (!button || button.disabled || !activeContextItem) return;
        const item = activeContextItem;
        const trigger = activeContextTrigger;
        const action = button.dataset.itemAction;
        closeItemContextMenu();
        if (action === 'search') await openScrapeForItem(item, {trigger});
        else if (action === 'auto') await openScrapeForItem(item, {automatic: true, trigger});
        else if (action === 'delete') await deleteMediaItem(item, trigger);
    });

    window.addEventListener('resize', closeItemContextMenuAfterViewportChange);
    window.visualViewport?.addEventListener('scroll', closeItemContextMenuAfterViewportChange);
    window.visualViewport?.addEventListener('resize', closeItemContextMenuAfterViewportChange);
    document.addEventListener('scroll', closeItemContextMenuAfterViewportChange, true);
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !$('lmItemContextMenu').hidden) {
            closeItemContextMenu({restoreFocus: true});
        }
    });

    document.addEventListener('visibilitychange', async () => {
        window.clearTimeout(pollTimer);
        pollTimer = null;
        if (!document.hidden) {
            await loadAll(false);
            schedulePoll();
        }
    });

    function resolveTargetTab() {
        const hashTab = (window.location.hash || '').replace('#', '').trim();
        const searchTab = new URLSearchParams(window.location.search).get('tab') || new URLSearchParams(window.location.search).get('view');
        const target = hashTab || searchTab;
        return ['tasks', 'sources', 'review', 'manual'].includes(target) ? target : 'tasks';
    }

    window.addEventListener('hashchange', () => {
        const target = resolveTargetTab();
        if (target !== currentTab) {
            switchTab(target, false);
        }
    });

    switchTab(resolveTargetTab(), false);

    loadAll(false, {includeItems: currentTab === 'manual'}).finally(schedulePoll);
    icons();
})();
