(function () {
    const root = document.querySelector('[data-subscription-center]');
    if (!root) return;
    const discoveryEnabled = root.dataset.discoveryEnabled === 'true';

    const state = {
        activeTab: 'media',
        media: [],
        watchlist: [],
        runs: [],
        mediaRequestId: 0,
        runsRequestId: 0,
        statsRequestId: 0,
        candidateRequestId: 0,
        mediaController: null,
        watchlistController: null,
        runsController: null,
        runsClearing: false,
        statsController: null,
        candidateController: null,
        editingId: null,
        mediaEditVersion: 0,
        watchlistContext: null,
        candidateSubscriptionId: null,
        loaded: {media: false, watchlist: false, runs: false},
        statsHydrated: false,
        mediaFormDefaults: null,
    };

    const modalReturnFocus = new WeakMap();
    const focusableSelector = [
        'a[href]',
        'button:not([disabled])',
        'input:not([disabled]):not([type="hidden"])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        '[tabindex]:not([tabindex="-1"])',
    ].join(',');

    const elements = {
        tabs: [...root.querySelectorAll('[data-subscription-tab]')],
        panels: [...root.querySelectorAll('[data-subscription-panel]')],
        mediaList: document.getElementById('mediaSubscriptionList'),
        watchlist: document.getElementById('subscriptionWatchlist'),
        runs: document.getElementById('subscriptionRunList'),
        mediaStatus: document.getElementById('mediaSubscriptionStatus'),
        mediaRefresh: document.getElementById('refreshMediaSubscriptions'),
        watchlistRefresh: document.getElementById('refreshSubscriptionWatchlist'),
        runsRefresh: document.getElementById('refreshSubscriptionRuns'),
        runsClear: document.getElementById('clearSubscriptionRuns'),
        createMedia: document.getElementById('createMediaSubscription'),
        mediaModal: document.getElementById('mediaSubModal'),
        mediaForm: document.getElementById('mediaSubForm'),
        mediaModalTitle: document.getElementById('mediaSubModalTitle'),
        mediaModalHint: document.getElementById('mediaSubModalHint'),
        mediaFormStatus: document.getElementById('mediaSubFormStatus'),
        mapping: document.getElementById('mediaMappingCandidates'),
        mappingList: document.getElementById('mediaMappingList'),
        mappingCount: document.getElementById('mediaMappingCount'),
        mediaSave: document.getElementById('mediaSubSaveBtn'),
        candidateModal: document.getElementById('mediaCandidateModal'),
        candidateTitle: document.getElementById('mediaCandidateTitle'),
        candidateHint: document.getElementById('mediaCandidateHint'),
        candidateList: document.getElementById('mediaCandidateList'),
        candidateStatus: document.getElementById('mediaCandidateStatus'),
    };

    const fields = {
        id: document.getElementById('ms_subscription_id'),
        provider: document.getElementById('ms_provider'),
        externalId: document.getElementById('ms_external_id'),
        tmdbId: document.getElementById('ms_tmdb_id'),
        mediaType: document.getElementById('ms_media_type'),
        monitorMode: document.getElementById('ms_monitor_mode'),
        seasons: document.getElementById('ms_seasons'),
        action: document.getElementById('ms_action'),
        target: document.getElementById('ms_download_target'),
        sites: document.getElementById('ms_sites'),
        interval: document.getElementById('ms_interval'),
        specials: document.getElementById('ms_include_specials'),
        enabled: document.getElementById('ms_enabled'),
        seasonsRow: document.getElementById('msSeasonsRow'),
        monitorRow: document.getElementById('msMonitorRow'),
        specialsRow: document.getElementById('msSpecialsRow'),
    };

    function renderIcons(target) {
        window.renderLucideIcons?.(target || root);
    }

    function lockElementHeight(element) {
        if (!element) return () => {};
        const height = element.getBoundingClientRect().height;
        if (height > 0) element.style.minHeight = `${Math.ceil(height)}px`;
        return () => window.requestAnimationFrame(() => window.requestAnimationFrame(() => { element.style.minHeight = ''; }));
    }

    function node(tag, className, text) {
        const item = document.createElement(tag);
        if (className) item.className = className;
        if (text !== undefined && text !== null) item.textContent = String(text);
        return item;
    }

    function icon(name) {
        const item = document.createElement('i');
        item.setAttribute('data-lucide', name);
        item.setAttribute('aria-hidden', 'true');
        return item;
    }

    async function apiJSON(path, options = {}, signal) {
        const headers = new Headers(options.headers || {});
        if (options.body !== undefined && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
        const response = await fetch(path, {...options, headers, signal});
        let payload = {};
        try { payload = await response.json(); } catch (_) { payload = {}; }
        // 已受理回执的 error 可描述部分失败或待核验，不等于整次请求失败。
        const acceptedReceipt = Number(payload?.request_id) > 0 && (
            (payload?.status === 'partial' && payload?.ok === true) || payload?.status === 'manual_review'
        );
        if (!response.ok || (payload?.error && !acceptedReceipt)) {
            const error = new Error(payload?.error || `请求失败（HTTP ${response.status}）`);
            error.status = response.status;
            error.payload = payload;
            throw error;
        }
        return payload;
    }

    function buttonBusy(button, busy, label = '') {
        if (!button) return;
        if (busy) {
            if (!button.dataset.idleHtml) button.dataset.idleHtml = button.innerHTML;
            if (!button.dataset.idleWidth) button.dataset.idleWidth = String(Math.ceil(button.getBoundingClientRect().width));
            if (button.dataset.idleWidth) button.style.width = `${button.dataset.idleWidth}px`;
            button.disabled = true;
            button.classList.add('is-loading');
            const text = label || button.querySelector('span')?.textContent || '处理中';
            button.replaceChildren(icon('loader-circle'), node('span', '', text));
            renderIcons(button);
            return;
        }
        button.disabled = false;
        button.classList.remove('is-loading');
        if (button.dataset.idleHtml) button.innerHTML = button.dataset.idleHtml;
        button.style.width = '';
        delete button.dataset.idleWidth;
        renderIcons(button);
    }

    function formatDate(value) {
        const raw = String(value || '').trim();
        if (!raw) return '尚未运行';
        const normalized = raw.includes('T') ? raw : raw.replace(' ', 'T');
        const date = new Date(normalized);
        if (!Number.isFinite(date.getTime())) return raw;
        return new Intl.DateTimeFormat('zh-CN', {
            year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', hour12: false,
        }).format(date).replace(/\//g, '-');
    }

    function formatSize(value) {
        const bytes = Number(value || 0);
        if (!Number.isFinite(bytes) || bytes <= 0) return '';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let current = bytes;
        let index = 0;
        while (current >= 1024 && index < units.length - 1) { current /= 1024; index += 1; }
        return `${current >= 10 || index === 0 ? current.toFixed(0) : current.toFixed(1)} ${units[index]}`;
    }

    function mediaDetailURL(item, resourceFocus = false, returnTo = '') {
        const params = new URLSearchParams();
        params.set('detail_provider', String(item.provider || 'tmdb'));
        params.set('detail_type', String(item.media_type || 'tv'));
        params.set('detail_id', String(item.external_id || item.tmdb_id || ''));
        if (resourceFocus) {
            params.set('resource_focus', '1');
            if (Number.isInteger(item.season) && Number.isInteger(item.episode)) {
                params.set('season', String(item.season));
                params.set('episode', String(item.episode));
            }
        }
        if (returnTo) params.set('return_to', returnTo);
        return `/discovery?${params.toString()}`;
    }

    function mediaSubscriptionLink(item) {
        return mediaDetailURL(item, false, '/rss#media');
    }

    function statusMeta(status, enabled = true) {
        if (!enabled || status === 'paused') return {label: '已暂停', className: 'is-paused', icon: 'pause'};
        return ({
            new: {label: '待首次检查', className: 'is-new', icon: 'sparkles'},
            checking: {label: '检查中', className: 'is-checking', icon: 'loader-circle'},
            satisfied: {label: '已满足', className: 'is-satisfied', icon: 'circle-check-big'},
            missing: {label: '发现缺失', className: 'is-missing', icon: 'circle-alert'},
            inconclusive: {label: '待核验', className: 'is-inconclusive', icon: 'shield-alert'},
            error: {label: '检查异常', className: 'is-error', icon: 'circle-x'},
            completed: {label: '已完成', className: 'is-satisfied', icon: 'circle-check-big'},
            failed: {label: '失败', className: 'is-error', icon: 'circle-x'},
            running: {label: '运行中', className: 'is-checking', icon: 'loader-circle'},
            cancelled: {label: '已取消', className: 'is-paused', icon: 'circle-slash'},
        })[status] || {label: status || '未知', className: 'is-new', icon: 'circle-help'};
    }

    function mediaStatusMeta(item) {
        const primary = String(item?.workflow?.primary || '');
        const workflowMeta = {
            submitted: {label: '已推送', className: 'is-submitted', icon: 'send'},
            downloading: {label: '下载中', className: 'is-downloading', icon: 'download'},
            processing: {label: '待整理入库', className: 'is-processing', icon: 'package-open'},
            manual_review: {label: '需要核验', className: 'is-inconclusive', icon: 'shield-alert'},
            delivery_failed: {label: '下载失败', className: 'is-error', icon: 'circle-x'},
            organize_skipped: {label: '已跳过整理', className: 'is-paused', icon: 'skip-forward'},
            candidate_waiting_auto: {label: '候选未达门槛', className: 'is-candidate', icon: 'list-filter'},
            candidate_waiting_confirm: {label: '候选待确认', className: 'is-candidate', icon: 'list-filter'},
            candidate_available: {label: '已找到候选', className: 'is-candidate', icon: 'list-filter'},
            missing_no_candidate: {label: '等待资源', className: 'is-missing', icon: 'circle-alert'},
        };
        return workflowMeta[primary] || statusMeta(primary || item?.status, item?.enabled);
    }

    function mediaWorkflowSummary(item, result) {
        const workflow = item.workflow && typeof item.workflow === 'object' ? item.workflow : {};
        const primary = String(workflow.primary || '');
        const available = Number(workflow.available_candidate_count || 0);
        const active = Number(workflow.active_count || 0);
        const missing = Math.max(Number(item.missing_count || 0), missingLabels(item).length, active);
        const unit = item.media_type === 'movie' ? '部' : '集';
        const target = downloadTargetLabel(item.download_target);
        if (primary === 'submitted') return `缺失 ${missing || active} ${unit} · 已推送至 ${target}，等待下载`;
        if (primary === 'downloading') return `缺失 ${missing || active} ${unit} · ${target} 正在下载，完成后将自动整理入库`;
        if (primary === 'processing') return `缺失 ${missing || active} ${unit} · 下载已完成，正在整理并等待媒体库入库`;
        if (primary === 'manual_review') return (workflow.attention_reasons || []).join('；') || `有 ${Number(workflow.manual_review_count || active)} 个任务需要人工核验，请查看资源候选或下载任务`;
        if (primary === 'delivery_failed') {
            const reason = (workflow.attention_reasons || []).join('；') || `缺失 ${missing} ${unit} · 最近一次下载失败`;
            return `${reason}。请在下载中心处理对应请求。`;
        }
        if (primary === 'organize_skipped') return `已有 ${Number(workflow.organize_skipped_count || 0)} 项跳过整理，等待核对媒体库`;
        if (primary === 'paused') return '订阅已暂停';
        if (primary === 'candidate_waiting_auto') return `缺失 ${missing} ${unit} · 已找到 ${available} 个候选，尚未满足自动下载条件`;
        if (primary === 'candidate_waiting_confirm') return `缺失 ${missing} ${unit} · ${available} 个候选等待你确认后推送`;
        if (primary === 'candidate_available') return `缺失 ${missing} ${unit} · 已找到 ${available} 个资源候选`;
        if (primary === 'missing_no_candidate') return `缺失 ${missing} ${unit} · 等待资源站返回可用资源`;
        return result.summary || item.last_error || (item.enabled ? '等待下一次媒体库巡检' : '订阅已暂停');
    }

    function actionLabel(action) {
        return ({notify: '仅通知', confirm: '人工确认', auto: '高置信自动下载'})[action] || action || '人工确认';
    }

    function downloadTargetLabel(target) {
        return ({qb: 'qBittorrent', both: '光鸭 + qB', guangya: '光鸭云盘'})[target] || '光鸭云盘';
    }

    function monitorLabel(item) {
        if (item.media_type === 'movie') return '上映后检查';
        if (item.monitor_mode === 'future') return '仅追后续新播';
        if (item.monitor_mode === 'selected') {
            const seasons = Array.isArray(item.seasons) ? item.seasons : [];
            return seasons.length ? `指定 ${seasons.map((value) => `S${String(value).padStart(2, '0')}`).join('、')}` : '指定季度';
        }
        return '全部已播缺集';
    }

    function missingLabels(item) {
        const missing = Array.isArray(item.missing) ? item.missing : [];
        return missing.map((entry) => entry.label || (entry.season !== undefined && entry.episode !== undefined
            ? `S${String(entry.season).padStart(2, '0')}E${String(entry.episode).padStart(2, '0')}` : '电影'));
    }

    function emptyState(iconName, title, hint) {
        const empty = node('div', 'subscription-empty');
        const mark = node('span', 'subscription-empty-icon');
        mark.append(icon(iconName));
        empty.append(mark, node('strong', '', title), node('span', '', hint));
        return empty;
    }

    function errorState(message, retry) {
        const empty = emptyState('triangle-alert', '读取失败', message || '请稍后重试');
        empty.classList.add('is-error');
        if (retry) {
            const button = node('button', 'jump-btn', '重新读取');
            button.type = 'button';
            button.prepend(icon('refresh-cw'));
            button.addEventListener('click', retry);
            empty.append(button);
        }
        renderIcons(empty);
        return empty;
    }

    function skeletonRows(count = 3, kind = 'media') {
        const stack = node('div', `subscription-skeleton-stack is-${kind}`);
        stack.setAttribute('aria-hidden', 'true');
        for (let index = 0; index < count; index += 1) {
            const row = node('div', `subscription-skeleton is-${kind}`);
            row.setAttribute('aria-hidden', 'true');
            row.append(node('span'), node('span'), node('span'));
            stack.append(row);
        }
        return stack;
    }

    function showSkeleton(container, count, kind) {
        container.dataset.skeletonShownAt = String(Date.now());
        container.replaceChildren(skeletonRows(count, kind));
    }

    async function settleSkeleton(container, minimumMs = 320) {
        const shownAt = Number(container?.dataset?.skeletonShownAt || 0);
        if (!shownAt) return;
        const wait = Math.max(0, minimumMs - (Date.now() - shownAt));
        if (wait) await new Promise((resolve) => window.setTimeout(resolve, wait));
        delete container.dataset.skeletonShownAt;
    }

    function renderMediaList(rows, matchedSubscription) {
        const list = elements.mediaList;
        list.replaceChildren();
        if (!rows.length) {
            list.append(matchedSubscription
                ? emptyState('radar', '媒体订阅已不存在', '可选择全部状态查看其他订阅。')
                : emptyState('radar', '暂无媒体订阅', '可从收藏清单创建追更，或使用 TMDB ID 新建订阅。'));
            renderIcons(list);
            return;
        }
        rows.forEach((item) => {
            const status = mediaStatusMeta(item);
            const result = item.result && typeof item.result === 'object' ? item.result : {};
            const workflow = item.workflow && typeof item.workflow === 'object' ? item.workflow : {};
            const missing = missingLabels(item);
            const candidateCount = Number(
                item.candidate_count ?? workflow.candidate_count ?? result.candidate_count ?? 0
            ) || 0;
            const card = node('article', 'media-subscription-card');
            card.dataset.subscriptionId = String(item.id);

            const art = node('div', 'media-subscription-art');
            art.append(icon(item.media_type === 'movie' ? 'film' : 'tv'));
            art.setAttribute('aria-hidden', 'true');

            const body = node('div', 'media-subscription-body');
            const heading = node('div', 'media-subscription-heading');
            const titleWrap = node('div');
            const title = node('a', '', item.title || '未命名媒体');
            title.href = mediaSubscriptionLink(item);
            title.dataset.mediaProfileLink = '';
            titleWrap.append(title);
            const meta = node('div', 'media-subscription-meta');
            [item.year, `TMDB ${item.tmdb_id}`, monitorLabel(item)].filter(Boolean).forEach((value) => meta.append(node('span', '', value)));
            titleWrap.append(meta);
            const badge = node('span', `subscription-status ${status.className}`);
            badge.append(icon(status.icon), node('span', '', status.label));
            heading.append(titleWrap, badge);

            const summary = node('p', 'media-subscription-summary', mediaWorkflowSummary(item, result));
            const details = node('div', 'media-subscription-details');
            [
                ['crosshair', actionLabel(item.action)],
                ['cloud-download', downloadTargetLabel(item.download_target)],
                ['history', `最近 ${formatDate(item.last_checked_at)}`],
                ['calendar-clock', item.enabled ? `下次 ${formatDate(item.next_check_at)}` : '调度已暂停'],
            ].forEach(([iconName, value]) => {
                const detail = node('span');
                detail.append(icon(iconName), node('span', '', value));
                details.append(detail);
            });
            body.append(heading, summary, details);

            if (missing.length) {
                const missingRow = node('div', 'media-subscription-missing');
                const missingTitle = node('strong', '', `缺失 ${missing.length} ${item.media_type === 'movie' ? '部' : '集'}`);
                missingTitle.prepend(icon('circle-alert'));
                missingRow.append(missingTitle);
                missing.slice(0, 3).forEach((label) => missingRow.append(node('span', '', label)));
                if (missing.length > 3) missingRow.append(node('span', 'is-more', `+${missing.length - 3}`));
                body.append(missingRow);
            }

            const actions = node('div', 'media-subscription-actions');
            const check = node('button', 'media-subscription-check');
            check.type = 'button'; check.dataset.mediaAction = 'check'; check.title = '立即检查媒体库'; check.setAttribute('aria-label', '立即检查媒体库');
            check.append(icon('scan-search'), node('span', '', '检查'));
            check.disabled = !item.enabled || item.status === 'checking';
            actions.append(check);
            if (candidateCount > 0) {
                const candidates = node('button', 'icon-action media-subscription-candidate-action');
                candidates.type = 'button'; candidates.dataset.mediaAction = 'candidates'; candidates.title = `查看 ${candidateCount} 个资源候选`; candidates.setAttribute('aria-label', `查看 ${candidateCount} 个资源候选`);
                candidates.append(icon('list-filter'), node('span', 'media-subscription-candidate-count', candidateCount > 99 ? '99+' : candidateCount));
                actions.append(candidates);
            }
            const edit = node('button', 'icon-action');
            edit.type = 'button'; edit.dataset.mediaAction = 'edit'; edit.title = '编辑媒体订阅'; edit.setAttribute('aria-label', '编辑媒体订阅'); edit.append(icon('pencil'));
            const toggle = node('button', 'icon-action');
            toggle.type = 'button'; toggle.dataset.mediaAction = 'toggle'; toggle.title = item.enabled ? '暂停媒体订阅' : '启用媒体订阅'; toggle.setAttribute('aria-label', toggle.title); toggle.append(icon(item.enabled ? 'pause' : 'play'));
            const remove = node('button', 'icon-action danger');
            remove.type = 'button'; remove.dataset.mediaAction = 'delete'; remove.title = '删除媒体订阅'; remove.setAttribute('aria-label', '删除媒体订阅'); remove.append(icon('trash-2'));
            actions.append(edit, toggle, remove);

            card.append(art, body, actions);
            list.append(card);
        });
        renderIcons(list);
    }

    async function loadStats() {
        state.statsController?.abort();
        const controller = new AbortController();
        state.statsController = controller;
        const requestId = state.statsRequestId + 1;
        state.statsRequestId = requestId;
        try {
            const stats = await apiJSON('/api/subscriptions/stats', {}, controller.signal);
            if (requestId !== state.statsRequestId) return;
            state.mediaFormDefaults = null;
            const defaults = stats.form_defaults;
            if (!defaults || !['provider', 'media_type', 'monitor_mode', 'action', 'download_target'].every((key) => typeof defaults[key] === 'string' && defaults[key])
                || !Array.isArray(defaults.seasons) || !Array.isArray(defaults.sites)
                || typeof defaults.enabled !== 'boolean' || typeof defaults.include_specials !== 'boolean'
                || !Number.isInteger(defaults.check_interval_minutes) || defaults.check_interval_minutes <= 0) {
                throw new Error('媒体订阅默认设置不完整，请刷新后重试');
            }
            state.mediaFormDefaults = defaults;
            const values = {
                subscriptionStatTotal: stats.total,
                subscriptionStatMediaActive: stats.media_active,
                subscriptionStatMissing: stats.media_missing,
                subscriptionStatRssPending: stats.rss_pending,
                subscriptionMediaBadge: stats.media_total,
                subscriptionRssBadge: stats.rss_total,
                subscriptionWatchlistBadge: stats.watchlist_total,
            };
            Object.entries(values).forEach(([id, value]) => {
                const element = document.getElementById(id);
                if (!element) return;
                const numeric = Number(value) || 0;
                if (state.statsHydrated && element.classList.contains('subscription-metric-value') && window.MFAnim) {
                    window.MFAnim.countUp(element, numeric, {duration: 0.6});
                } else {
                    element.textContent = String(numeric);
                    element.dataset.countValue = String(numeric);
                }
            });
            state.statsHydrated = true;
        } catch (error) {
            if (error.name !== 'AbortError') console.warn('订阅中心统计读取失败', error);
        } finally {
            if (state.statsController === controller) state.statsController = null;
        }
    }

    async function collectPages(path, signal, identity) {
        const base = new URL(path, window.location.origin);
        // 媒体订阅按更新时间分页。调度领取或保存可能让尚未读取的订阅越过游标。
        for (let attempt = 0; attempt < 2; attempt++) {
            const rows = [];
            const ids = new Set();
            let total = null;
            let next = null;
            let changed = false;
            do {
                const url = new URL(base);
                for (const [key, value] of Object.entries(next || {})) url.searchParams.set(key, value);
                const page = await apiJSON(`${url.pathname}${url.search}`, {}, signal);
                if (!Array.isArray(page.items) || (page.has_more && (!page.next || JSON.stringify(page.next) === JSON.stringify(next)))) {
                    throw new Error('列表续页信息不完整，请刷新重试');
                }
                rows.push(...page.items);
                next = page.has_more ? page.next : null;
                if (identity) {
                    total ??= page.total;
                    for (const row of page.items) ids.add(identity(row));
                    changed = page.total !== total || ids.size !== rows.length
                        || ids.size > total || (next ? ids.size >= total : ids.size !== total);
                }
            } while (next && !changed);
            if (!changed) return rows;
        }
        throw new Error('读取期间媒体订阅列表发生变化，请刷新重试');
    }

    async function loadMedia({preserve = true} = {}) {
        state.mediaController?.abort();
        const controller = new AbortController();
        state.mediaController = controller;
        const requestId = state.mediaRequestId + 1;
        state.mediaRequestId = requestId;
        const frame = elements.mediaList.closest('.subscription-list-frame');
        frame?.setAttribute('aria-busy', 'true');
        buttonBusy(elements.mediaRefresh, true, '刷新');
        const hadContent = elements.mediaList.childElementCount > 0;
        let skeletonTimer = null;
        if (!hadContent || !preserve) {
            skeletonTimer = window.setTimeout(() => {
                if (requestId !== state.mediaRequestId || elements.mediaList.childElementCount) return;
                showSkeleton(elements.mediaList, 2, 'media');
            }, 320);
        }
        const status = elements.mediaStatus.value;
        const subscriptionId = elements.mediaStatus.selectedOptions[0]?.dataset.subscriptionId;
        try {
            let rows;
            if (subscriptionId) {
                const item = await apiJSON(`/api/subscriptions/media/${encodeURIComponent(subscriptionId)}`, {}, controller.signal)
                    .catch((error) => {
                        if (error.status === 404) return null;
                        throw error;
                    });
                rows = item ? [item] : [];
            } else {
                const query = status ? `?status=${encodeURIComponent(status)}` : '';
                rows = await collectPages(`/api/subscriptions/media${query}`, controller.signal, item => item.id);
            }
            if (requestId !== state.mediaRequestId) return;
            await settleSkeleton(elements.mediaList);
            if (requestId !== state.mediaRequestId) return;
            state.media = rows;
            state.loaded.media = true;
            const releaseHeight = preserve && hadContent ? lockElementHeight(elements.mediaList) : () => {};
            renderMediaList(state.media, Boolean(subscriptionId));
            releaseHeight();
            loadStats();
        } catch (error) {
            if (error.name === 'AbortError' || requestId !== state.mediaRequestId) return;
            if (!hadContent || !preserve) {
                await settleSkeleton(elements.mediaList);
                if (requestId !== state.mediaRequestId) return;
                elements.mediaList.replaceChildren(errorState(error.message, () => loadMedia({preserve: false})));
            } else appAlert?.({type: 'error', title: '媒体订阅读取失败', message: error.message});
        } finally {
            if (skeletonTimer) window.clearTimeout(skeletonTimer);
            if (requestId === state.mediaRequestId) {
                frame?.setAttribute('aria-busy', 'false');
                buttonBusy(elements.mediaRefresh, false);
                state.mediaController = null;
            }
        }
    }

    function watchlistLink(item, resourceFocus = false) {
        return mediaDetailURL(item, resourceFocus, '/rss#watchlist');
    }

    function renderWatchlist(rows) {
        elements.watchlist.replaceChildren();
        document.getElementById('subscriptionWatchlistBadge').textContent = String(rows.length);
        if (!rows.length) {
            elements.watchlist.append(emptyState('bookmark', '收藏清单为空', '收藏媒体后，可在这里转为追更订阅。'));
            renderIcons(elements.watchlist);
            return;
        }
        rows.forEach((item) => {
            const card = node('article', 'subscription-watch-card');
            card.dataset.provider = item.provider || '';
            card.dataset.externalId = item.external_id || '';
            card.dataset.mediaType = item.media_type || '';
            const poster = node('a', 'subscription-watch-poster');
            if (discoveryEnabled) {
                poster.href = watchlistLink(item);
                poster.dataset.mediaProfileLink = '';
            }
            if (item.poster_url) {
                const image = document.createElement('img');
                image.src = item.poster_url; image.alt = `${item.title || '媒体'} 海报`; image.loading = 'lazy'; image.width = 180; image.height = 270;
                image.addEventListener('error', () => { image.remove(); poster.append(icon(item.media_type === 'movie' ? 'film' : 'tv')); renderIcons(poster); }, {once: true});
                poster.append(image);
            } else poster.append(icon(item.media_type === 'movie' ? 'film' : 'tv'));
            const body = node('div', 'subscription-watch-body');
            const title = node('a', '', item.title || '未命名媒体');
            if (discoveryEnabled) {
                title.href = watchlistLink(item);
                title.dataset.mediaProfileLink = '';
            }
            const meta = node('div', 'subscription-watch-meta');
            [item.year, item.provider?.toUpperCase(), item.media_type === 'movie' ? '电影' : '剧集'].filter(Boolean).forEach((value) => meta.append(node('span', '', value)));
            body.append(title, meta);
            if (item.subscription) {
                const status = mediaStatusMeta(item.subscription);
                const badge = node('span', `subscription-status ${status.className}`);
                badge.append(icon(status.icon), node('span', '', `已订阅 · ${status.label}`));
                body.append(badge);
            } else {
                const badge = node('span', 'subscription-status is-unsubscribed');
                badge.append(icon('bookmark'), node('span', '', '已收藏 · 待创建追更'));
                body.append(badge);
            }
            const actions = node('div', 'subscription-watch-actions');
            const primary = node(
                'button',
                'rss-btn is-accent subscription-watch-primary',
                item.subscription ? '管理订阅' : '创建订阅',
            );
            primary.type = 'button';
            primary.dataset.watchAction = item.subscription ? 'manage' : 'subscribe';
            primary.prepend(icon(item.subscription ? 'settings-2' : 'bell-plus'));
            actions.append(primary);
            (discoveryEnabled ? [
                ['panel-top-open', '媒体档案', watchlistLink(item)],
                ['search', '搜索资源', watchlistLink(item, true)],
                ['download', '打开资源工作台', watchlistLink(item, true)],
            ] : []).forEach(([iconName, label, href]) => {
                const action = node('a', 'icon-action subscription-watch-icon');
                action.href = href;
                action.dataset.mediaProfileLink = '';
                action.title = label;
                action.setAttribute('aria-label', label);
                action.append(icon(iconName));
                actions.append(action);
            });
            const remove = node('button', 'icon-action danger subscription-watch-icon');
            remove.type = 'button';
            remove.dataset.watchAction = 'remove';
            remove.title = '取消收藏';
            remove.setAttribute('aria-label', '取消收藏');
            remove.append(icon('bookmark-x'));
            actions.append(remove);
            card.append(poster, body, actions);
            elements.watchlist.append(card);
        });
        renderIcons(elements.watchlist);
    }

    async function loadWatchlist({preserve = true} = {}) {
        state.watchlistController?.abort();
        const controller = new AbortController();
        state.watchlistController = controller;
        const frame = elements.watchlist.closest('.subscription-list-frame');
        frame?.setAttribute('aria-busy', 'true');
        buttonBusy(elements.watchlistRefresh, true, '刷新');
        const hadContent = elements.watchlist.childElementCount > 0;
        const timer = hadContent ? undefined : window.setTimeout(() => {
            if (!controller.signal.aborted) showSkeleton(elements.watchlist, 6, 'watchlist');
        }, 320);
        try {
            const rows = await collectPages('/api/subscriptions/watchlist', controller.signal);
            if (controller.signal.aborted) return;
            await settleSkeleton(elements.watchlist);
            if (controller.signal.aborted) return;
            state.watchlist = rows;
            state.loaded.watchlist = true;
            const releaseHeight = preserve && hadContent ? lockElementHeight(elements.watchlist) : () => {};
            renderWatchlist(state.watchlist);
            releaseHeight();
        } catch (error) {
            if (controller.signal.aborted) return;
            state.loaded.watchlist = false;
            if (!hadContent || !preserve) {
                await settleSkeleton(elements.watchlist);
                if (controller.signal.aborted) return;
                elements.watchlist.replaceChildren(errorState(error.message, () => loadWatchlist({preserve: false})));
            } else appAlert?.({type: 'error', title: '收藏清单读取失败', message: error.message});
        } finally {
            window.clearTimeout(timer);
            if (!controller.signal.aborted) {
                frame?.setAttribute('aria-busy', 'false');
                buttonBusy(elements.watchlistRefresh, false);
                state.watchlistController = null;
            }
        }
    }

    function runStatus(status) {
        const meta = statusMeta(status);
        return [meta.label, meta.className, meta.icon];
    }

    function renderRuns(rows) {
        elements.runs.replaceChildren();
        if (!rows.length) {
            elements.runs.append(emptyState('history', '暂无巡检记录', '媒体订阅完成首次检查后会在这里留下结果。'));
            renderIcons(elements.runs);
            return;
        }
        rows.forEach((item) => {
            const [label, className, iconName] = runStatus(item.status);
            const payload = item.payload && typeof item.payload === 'object' ? item.payload : {};
            const row = node('article', 'subscription-run-row');
            const mark = node('span', `subscription-run-mark ${className}`); mark.append(icon(iconName));
            const body = node('div', 'subscription-run-body');
            const head = node('div', 'subscription-run-head');
            const title = node('strong', '', item.title || `媒体订阅 #${item.subscription_id}`);
            const badge = node('span', `subscription-status ${className}`); badge.append(node('span', '', label));
            head.append(title, badge);
            const summary = node('p', '', item.error || item.summary || payload.summary || '巡检已完成');
            const meta = node('div', 'subscription-run-meta');
            [item.trigger_type === 'manual' ? '手动检查' : '定时检查', formatDate(item.started_at), item.media_type === 'movie' ? '电影' : '剧集', `TMDB ${item.tmdb_id || '-'}`].forEach((value) => meta.append(node('span', '', value)));
            body.append(head, summary, meta);
            const counts = node('div', 'subscription-run-counts');
            [['缺失', payload.missing_count], ['候选', payload.candidate_count], ['自动提交', payload.auto_submitted]].forEach(([name, value]) => {
                if (value === undefined || value === null) return;
                const cell = node('span'); cell.append(node('small', '', name), node('b', '', String(value))); counts.append(cell);
            });
            row.append(mark, body, counts);
            elements.runs.append(row);
        });
        renderIcons(elements.runs);
    }

    async function loadRuns({preserve = true} = {}) {
        state.runsController?.abort();
        const controller = new AbortController();
        state.runsController = controller;
        const requestId = state.runsRequestId + 1;
        state.runsRequestId = requestId;
        const frame = elements.runs.closest('.subscription-list-frame');
        frame?.setAttribute('aria-busy', 'true');
        buttonBusy(elements.runsRefresh, true, '刷新');
        elements.runsClear.disabled = true;
        const hadContent = elements.runs.childElementCount > 0;
        let timer = null;
        if (!hadContent || !preserve) timer = window.setTimeout(() => {
            if (requestId === state.runsRequestId && !elements.runs.childElementCount) showSkeleton(elements.runs, 4, 'runs');
        }, 320);
        try {
            const rows = await apiJSON('/api/subscriptions/runs?limit=100', {}, controller.signal);
            if (requestId !== state.runsRequestId) return;
            await settleSkeleton(elements.runs);
            if (requestId !== state.runsRequestId) return;
            state.runs = Array.isArray(rows) ? rows : [];
            state.loaded.runs = true;
            const releaseHeight = preserve && hadContent ? lockElementHeight(elements.runs) : () => {};
            renderRuns(state.runs);
            releaseHeight();
        } catch (error) {
            if (error.name === 'AbortError' || requestId !== state.runsRequestId) return;
            if (!hadContent || !preserve) {
                await settleSkeleton(elements.runs);
                if (requestId !== state.runsRequestId) return;
                elements.runs.replaceChildren(errorState(error.message, () => loadRuns({preserve: false})));
            } else appAlert?.({type: 'error', title: '运行记录读取失败', message: error.message});
        } finally {
            if (timer) window.clearTimeout(timer);
            if (requestId === state.runsRequestId) {
                frame?.setAttribute('aria-busy', 'false');
                buttonBusy(elements.runsRefresh, false);
                state.runsController = null;
                elements.runsClear.disabled = state.runsClearing || !state.runs.length;
            }
        }
    }

    async function clearRuns() {
        if (state.runsClearing) return;
        state.runsClearing = true;
        try {
            const confirmed = await appConfirm({
                title: '清除运行记录',
                message: '清除全部已结束的媒体巡检记录（含未显示的历史记录），保留运行中的记录。订阅、候选资源、下载任务和媒体文件不受影响。',
                confirmText: '清除记录', danger: true, trigger: elements.runsClear,
            });
            if (!confirmed) return;
            buttonBusy(elements.runsClear, true, '清除');
            const result = await apiJSON('/api/subscriptions/runs', {method: 'DELETE'});
            await loadRuns({preserve: true});
            window.showToast?.(`已清除 ${result.deleted} 条记录${result.retained ? `，保留 ${result.retained} 条运行中记录` : ''}`, 'success');
        } catch (error) {
            appAlert?.({type: 'error', title: '清除运行记录失败', message: error.message});
        } finally {
            state.runsClearing = false;
            buttonBusy(elements.runsClear, false);
            elements.runsClear.disabled = Boolean(state.runsController) || !state.runs.length;
        }
    }

    let calendar;

    function activateTab(name, {focus = false} = {}) {
        const normalized = elements.tabs.some(tab => tab.dataset.subscriptionTab === name) ? name : 'media';
        const nextPanel = elements.panels.find((panel) => panel.dataset.subscriptionPanel === normalized);
        state.activeTab = normalized;
        elements.tabs.forEach((tab) => {
            const active = tab.dataset.subscriptionTab === normalized;
            tab.classList.toggle('is-active', active);
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
            if (active && focus) tab.focus({preventScroll: true});
        });
        elements.panels.forEach((panel) => {
            const active = panel === nextPanel;
            panel.hidden = !active;
            panel.classList.toggle('is-active', active);
        });
        const url = new URL(window.location.href);
        url.hash = normalized === 'media' ? '' : normalized;
        if (normalized !== 'calendar') {
            url.searchParams.delete('calendar_day');
            url.searchParams.delete('calendar_view');
        }
        window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
        if (normalized === 'calendar') {
            calendar ??= window.createSubscriptionCalendar({apiJSON, node, icon, mediaDetailURL, discoveryEnabled, renderIcons});
        }
        calendar?.setActive(normalized === 'calendar');
        if (normalized === 'media' && !state.loaded.media) return loadMedia({preserve: false});
        if (normalized === 'rss') return window.ensureRssPanelLoaded?.() || Promise.resolve();
        if (normalized === 'watchlist' && !state.loaded.watchlist) return loadWatchlist({preserve: false});
        if (normalized === 'runs' && !state.loaded.runs) return loadRuns({preserve: false});
        return Promise.resolve();
    }

    function syncMediaForm() {
        const movie = fields.mediaType.value === 'movie';
        fields.monitorRow.hidden = movie;
        fields.seasonsRow.hidden = movie || fields.monitorMode.value !== 'selected';
        fields.specialsRow.hidden = movie;
        fields.seasons.required = !movie && fields.monitorMode.value === 'selected';
        if (movie) { fields.monitorMode.value = 'missing'; fields.seasons.value = ''; fields.specials.checked = false; }
    }

    function openModal(modal, trigger) {
        if (!modal) return;
        if (modal === elements.mediaModal) {
            state.mediaEditVersion += 1;
            buttonBusy(elements.mediaSave, false);
        }
        const version = state.mediaEditVersion;
        modalReturnFocus.set(modal, trigger instanceof HTMLElement ? trigger : document.activeElement);
        modal.style.display = 'flex';
        modal.setAttribute('aria-hidden', 'false');
        document.body.classList.add('subscription-modal-open');
        window.requestAnimationFrame(() => {
            if (modal.getAttribute('aria-hidden') === 'true') return;
            if (modal === elements.mediaModal && version !== state.mediaEditVersion) return;
            if (modal.contains(document.activeElement)) return;
            modal.querySelector('input:not([type="hidden"]),select,button')?.focus?.({preventScroll: true});
        });
        renderIcons(modal);
    }

    function closeModal(modal) {
        if (!modal) return;
        if (modal === elements.mediaModal) {
            // 保存可能已在服务端完成；只取消此编辑会话对后续 UI 的接管。
            state.mediaEditVersion += 1;
            buttonBusy(elements.mediaSave, false);
        }
        modal.style.display = 'none';
        modal.setAttribute('aria-hidden', 'true');
        const hasVisibleModal = [...document.querySelectorAll('.rss-sub-modal')].some((item) => item.style.display === 'flex' && item.getAttribute('aria-hidden') !== 'true');
        if (!hasVisibleModal) document.body.classList.remove('subscription-modal-open');
        const returnFocus = modalReturnFocus.get(modal);
        modalReturnFocus.delete(modal);
        returnFocus?.focus?.({preventScroll: true});
    }

    function visibleSubscriptionModal() {
        const visible = [...document.querySelectorAll('.rss-sub-modal')].filter((modal) => modal.style.display === 'flex' && modal.getAttribute('aria-hidden') !== 'true');
        return visible.at(-1) || null;
    }

    function trapModalFocus(event, modal) {
        if (event.key !== 'Tab' || !modal) return;
        const focusable = [...modal.querySelectorAll(focusableSelector)].filter((item) => item.offsetParent !== null);
        if (!focusable.length) { event.preventDefault(); modal.focus?.(); return; }
        const first = focusable[0];
        const last = focusable.at(-1);
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }

    function closeCandidateModal() {
        state.candidateController?.abort();
        state.candidateController = null;
        state.candidateRequestId += 1;
        state.candidateSubscriptionId = null;
        closeModal(elements.candidateModal);
    }

    window.openSubscriptionModal = openModal;
    window.closeSubscriptionModal = closeModal;

    function formatLegacyMediaInterval(minutes) {
        const value = Number(minutes);
        if (value >= 1440 && value % 1440 === 0) return `每 ${value / 1440} 天`;
        if (value >= 60 && value % 60 === 0) return `每 ${value / 60} 小时`;
        return `每 ${value} 分钟`;
    }

    function clearLegacyMediaInterval() {
        fields.interval.querySelector('[data-legacy-interval]')?.remove();
        delete fields.interval.dataset.legacyInterval;
    }

    function setMediaInterval(value, {preserveLegacy = false} = {}) {
        clearLegacyMediaInterval();
        const normalized = String(Number(value) || state.mediaFormDefaults.check_interval_minutes);
        const supported = Array.from(fields.interval.options).some((option) => option.value === normalized);
        if (preserveLegacy && !supported) {
            const option = new Option(`当前旧设置：${formatLegacyMediaInterval(normalized)}`, normalized, true, true);
            option.disabled = true;
            option.dataset.legacyInterval = 'true';
            fields.interval.prepend(option);
            fields.interval.dataset.legacyInterval = normalized;
            return;
        }
        fields.interval.value = normalized;
    }

    function resetMediaForm() {
        const defaults = state.mediaFormDefaults;
        if (!defaults) {
            void appAlert?.({type: 'error', title: '媒体订阅默认设置未就绪', message: '请刷新订阅页面后重试。'});
            return false;
        }
        state.editingId = null;
        state.watchlistContext = null;
        fields.id.value = '';
        fields.provider.value = defaults.provider;
        fields.externalId.value = '';
        fields.tmdbId.value = '';
        fields.tmdbId.disabled = false;
        fields.mediaType.value = defaults.media_type;
        fields.mediaType.disabled = false;
        fields.monitorMode.value = defaults.monitor_mode;
        fields.seasons.value = defaults.seasons.join(', ');
        fields.action.value = defaults.action;
        fields.target.value = defaults.download_target;
        fields.sites.value = defaults.sites.join(', ');
        setMediaInterval(defaults.check_interval_minutes);
        fields.specials.checked = defaults.include_specials;
        fields.enabled.checked = defaults.enabled;
        elements.mediaFormStatus.textContent = '';
        elements.mapping.hidden = true;
        elements.mappingList.replaceChildren();
        elements.mappingCount.textContent = '';
        elements.mediaModalTitle.textContent = '新建媒体订阅';
        elements.mediaModalHint.textContent = '使用 TMDB ID 建立可靠的媒体身份。';
        syncMediaForm();
        return true;
    }

    function openCreateMedia(trigger = elements.createMedia) {
        if (!resetMediaForm()) return;
        openModal(elements.mediaModal, trigger);
    }

    function openEditMedia(item, trigger) {
        if (!resetMediaForm()) return;
        state.editingId = Number(item.id);
        fields.id.value = String(item.id);
        fields.provider.value = item.provider || fields.provider.value;
        fields.externalId.value = item.external_id || item.tmdb_id || '';
        fields.tmdbId.value = item.tmdb_id || '';
        fields.tmdbId.disabled = true;
        fields.mediaType.value = item.media_type || fields.mediaType.value;
        fields.mediaType.disabled = true;
        fields.monitorMode.value = item.monitor_mode || fields.monitorMode.value;
        fields.seasons.value = Array.isArray(item.seasons) ? item.seasons.join(', ') : '';
        fields.action.value = item.action || fields.action.value;
        fields.target.value = item.download_target || fields.target.value;
        fields.sites.value = Array.isArray(item.sites) ? item.sites.join(', ') : '';
        setMediaInterval(item.check_interval_minutes, {preserveLegacy: true});
        fields.specials.checked = Boolean(item.include_specials);
        fields.enabled.checked = Boolean(item.enabled);
        elements.mediaModalTitle.textContent = `编辑 · ${item.title || '媒体订阅'}`;
        elements.mediaModalHint.textContent = `TMDB ${item.tmdb_id} · 保存后将重新排定检查。`;
        syncMediaForm();
        openModal(elements.mediaModal, trigger);
    }

    async function openWatchlistSubscription(item, trigger) {
        if (item.subscription) {
            if (elements.mediaStatus && elements.mediaStatus.value) {
                elements.mediaStatus.value = '';
            }
            await activateTab('media');
            await loadMedia({preserve: true});
            const card = root.querySelector(`[data-subscription-id="${item.subscription.id}"]`);
            await new Promise((resolve) => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
            if (card) {
                card.tabIndex = -1;
                const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
                card.scrollIntoView({behavior: reducedMotion ? 'auto' : 'smooth', block: 'center'});
                card.focus({preventScroll: true});
                card.classList.add('is-focus-target');
                window.setTimeout(() => card.classList.remove('is-focus-target'), 1400);
            } else {
                appAlert?.({type: 'warning', title: '订阅未找到', message: '订阅列表可能已发生变化，请刷新收藏清单后重试。'});
            }
            return;
        }
        if (!resetMediaForm()) return;
        state.watchlistContext = item;
        fields.provider.value = item.provider || fields.provider.value;
        fields.externalId.value = item.external_id || '';
        fields.mediaType.value = item.media_type || fields.mediaType.value;
        fields.mediaType.disabled = true;
        if (item.provider === 'tmdb') fields.tmdbId.value = item.external_id || '';
        elements.mediaModalTitle.textContent = `创建追更 · ${item.title || '收藏媒体'}`;
        elements.mediaModalHint.textContent = [item.year, item.provider?.toUpperCase()].filter(Boolean).join(' · ') || '将收藏项映射到 TMDB 后建立订阅。';
        syncMediaForm();
        openModal(elements.mediaModal, trigger);
    }

    function renderMappingCandidates(candidates) {
        const rows = Array.isArray(candidates) ? candidates.filter((item) => /^\d{1,10}$/.test(String(item.tmdb_id || item.id || ''))) : [];
        elements.mappingList.replaceChildren();
        const visibleRows = rows.slice(0, 8);
        elements.mappingCount.textContent = rows.length > visibleRows.length
            ? `显示 ${visibleRows.length} / ${rows.length} 项`
            : `${rows.length} 项`;
        elements.mapping.hidden = !rows.length;
        visibleRows.forEach((item) => {
            const button = node('button', 'subscription-mapping-option');
            button.type = 'button';
            button.dataset.tmdbId = String(item.tmdb_id || item.id || '');
            const copy = node('span');
            copy.append(node('strong', '', item.title || item.name || '未命名媒体'));
            copy.append(node('small', '', [item.year || '年份未知', `TMDB ${button.dataset.tmdbId}`].join(' · ')));
            const score = Number(item.score || 0);
            if (score > 0) button.append(copy, node('b', '', `${Math.round(score * 100)}%`));
            else button.append(copy, icon('chevron-right'));
            button.addEventListener('click', () => {
                fields.tmdbId.value = button.dataset.tmdbId;
                elements.mappingList.querySelectorAll('.subscription-mapping-option').forEach((row) => row.classList.toggle('is-selected', row === button));
                elements.mediaFormStatus.textContent = `已选择 TMDB ${button.dataset.tmdbId}，请确认后保存`;
                fields.tmdbId.focus({preventScroll: true});
            });
            elements.mappingList.append(button);
        });
        renderIcons(elements.mapping);
    }

    function parseIntegerList(value) {
        const raw = String(value || '').trim();
        if (!raw) return [];
        const result = [];
        raw.split(/[，,\s]+/).filter(Boolean).forEach((part) => {
            if (!/^\d{1,3}$/.test(part)) throw new Error('季度必须是 0 到 100 的整数');
            const number = Number(part);
            if (number < 0 || number > 100) throw new Error('季度必须是 0 到 100 的整数');
            if (!result.includes(number)) result.push(number);
        });
        return result.sort((a, b) => a - b);
    }

    function parseSites(value) {
        return [...new Set(String(value || '').split(/[，,\s]+/).map((item) => item.trim().toLowerCase()).filter(Boolean))];
    }

    function refreshSubscriptionViews() {
        const needsWatchlist = state.loaded.watchlist || state.watchlistController || state.activeTab === 'watchlist';
        return Promise.all([loadMedia(), loadStats(), needsWatchlist && loadWatchlist()]);
    }

    async function saveMediaSubscription(event) {
        event.preventDefault();
        if (elements.mediaSave.disabled) return;
        const version = state.mediaEditVersion;
        const isCurrent = () => version === state.mediaEditVersion;
        elements.mediaFormStatus.textContent = '';
        let seasons;
        try { seasons = parseIntegerList(fields.seasons.value); } catch (error) { elements.mediaFormStatus.textContent = error.message; fields.seasons.focus(); return; }
        const tmdbId = fields.tmdbId.value.trim();
        const canMapWatchlist = Boolean(state.watchlistContext && state.watchlistContext.provider !== 'tmdb' && !tmdbId);
        if (!canMapWatchlist && (!/^\d{1,10}$/.test(tmdbId) || Number(tmdbId) <= 0)) {
            elements.mediaFormStatus.textContent = '请输入有效的 TMDB ID';
            fields.tmdbId.focus();
            return;
        }
        if (fields.mediaType.value === 'tv' && fields.monitorMode.value === 'selected' && !seasons.length) {
            elements.mediaFormStatus.textContent = '指定季度模式至少填写一个季度';
            fields.seasons.focus();
            return;
        }
        const payload = {
            tmdb_id: tmdbId,
            media_type: fields.mediaType.value,
            monitor_mode: fields.mediaType.value === 'movie' ? 'missing' : fields.monitorMode.value,
            seasons: fields.mediaType.value === 'movie' ? [] : seasons,
            include_specials: fields.mediaType.value === 'tv' && fields.specials.checked,
            action: fields.action.value,
            download_target: fields.target.value,
            sites: parseSites(fields.sites.value),
            check_interval_minutes: Number(fields.interval.value),
            enabled: fields.enabled.checked,
        };
        let path = '/api/subscriptions/media';
        let method = 'POST';
        if (state.editingId) {
            path = `/api/subscriptions/media/${state.editingId}`;
            method = 'PUT';
            delete payload.tmdb_id;
            delete payload.media_type;
            if (fields.interval.dataset.legacyInterval === fields.interval.value) {
                delete payload.check_interval_minutes;
            }
        } else if (state.watchlistContext) {
            path = '/api/subscriptions/media/from-watchlist';
            payload.provider = state.watchlistContext.provider;
            payload.external_id = state.watchlistContext.external_id;
        } else {
            payload.provider = fields.provider.value;
            payload.external_id = tmdbId;
        }
        buttonBusy(elements.mediaSave, true, '保存中');
        try {
            const result = await apiJSON(path, {method, body: JSON.stringify(payload)});
            const ownsEditor = isCurrent();
            if (ownsEditor) closeModal(elements.mediaModal);
            const closedVersion = state.mediaEditVersion;
            await refreshSubscriptionViews();
            if (!ownsEditor || closedVersion !== state.mediaEditVersion) return;
            appAlert?.({type: 'success', title: result.created ? '媒体订阅已创建' : '媒体订阅已更新', message: '系统将按检查周期核对媒体库，并避免重复下载。'});
        } catch (error) {
            if (!isCurrent()) return;
            const candidates = Array.isArray(error.payload?.candidates) ? error.payload.candidates : [];
            if (error.payload?.code === 'mapping_required' && candidates.length) {
                renderMappingCandidates(candidates);
                elements.mediaFormStatus.textContent = '请选择下方正确的 TMDB 媒体，再次保存即可';
                const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
                elements.mapping.scrollIntoView({behavior: reducedMotion ? 'auto' : 'smooth', block: 'nearest'});
            } else {
                elements.mediaFormStatus.textContent = error.message;
            }
        } finally {
            if (isCurrent()) buttonBusy(elements.mediaSave, false);
        }
    }

    async function checkMedia(item, trigger) {
        buttonBusy(trigger, true, '检查中');
        try {
            const {result} = await apiJSON(`/api/subscriptions/media/${item.id}/check`, {method: 'POST'});
            const missing = Number(result.missing_count || 0);
            const candidates = Number(result.candidate_count || 0);
            await Promise.all([refreshSubscriptionViews(), loadRuns()]);
            appAlert?.({
                type: result.status === 'error' ? 'error' : result.status === 'inconclusive' ? 'warning' : 'success',
                title: '媒体巡检完成',
                message: `${result.summary || '检查完成'}\n缺失 ${missing} 项 · 候选 ${candidates} 项`,
            });
        } catch (error) {
            appAlert?.({type: error.payload?.code === 'busy' ? 'warning' : 'error', title: '媒体巡检未完成', message: error.message});
        } finally {
            buttonBusy(trigger, false);
        }
    }

    async function toggleMedia(item, trigger) {
        buttonBusy(trigger, true, item.enabled ? '暂停中' : '启用中');
        try {
            await apiJSON(`/api/subscriptions/media/${item.id}`, {method: 'PUT', body: JSON.stringify({enabled: !item.enabled})});
            await refreshSubscriptionViews();
        } catch (error) {
            appAlert?.({type: 'error', title: item.enabled ? '暂停失败' : '启用失败', message: error.message});
        } finally { buttonBusy(trigger, false); }
    }

    async function deleteMedia(item) {
        const confirmed = await appConfirm?.({title: '删除媒体订阅', message: `删除“${item.title || '该媒体'}”的追更配置和候选记录？已提交的下载任务与媒体文件不会被删除。`, confirmText: '删除订阅', danger: true});
        if (!confirmed) return;
        try {
            await apiJSON(`/api/subscriptions/media/${item.id}`, {method: 'DELETE'});
            await refreshSubscriptionViews();
        } catch (error) { appAlert?.({type: 'error', title: '删除失败', message: error.message}); }
    }

    function candidateLabel(item) {
        if (item.season !== null && item.season !== undefined && item.episode !== null && item.episode !== undefined) {
            return `S${String(item.season).padStart(2, '0')}E${String(item.episode).padStart(2, '0')}`;
        }
        return '电影';
    }

    const candidateDeliveryStates = {
        cancelled: {label: '已停止跟踪', tone: 'warning', hint: '取消后不会自动重启。请重新检查或搜索，并手动选择新资源。'},
        completed: {label: '已入库', tone: 'success', requestView: 'logs'},
        submitted: {label: '已提交', tone: 'submitted'},
        downloading: {label: '下载中', tone: 'downloading'},
        processing: {label: '等待入库', tone: 'processing'},
        organize_skipped: {label: '已跳过整理', tone: 'submitted', requestView: 'logs'},
        manual_review: {label: '需要核验', tone: 'warning', requestView: 'issues'},
        postprocess_confirmation: {label: '需要人工确认', tone: 'warning', requestView: 'logs'},
        postprocess_review: {label: '请核对整理日志', tone: 'warning', requestView: 'logs'},
        failed: {label: '下载失败', tone: 'error', requestView: 'issues'},
        postprocess_failed: {label: '处理失败', tone: 'error', requestView: 'logs'},
    };

    function candidateReasons(item) {
        const reasons = Array.isArray(item.match_reasons) ? item.match_reasons : [];
        const availability = ['download_ready', 'download_resolvable', '已取得下载入口', '可在提交前解析下载地址', '可直接提交', '可直接提交下载'];
        const positions = {exact_episode: '精确匹配', episode_pack: '多集资源', season_pack: '整季资源', conflict: '季集冲突'};
        return reasons.filter((reason) => item.status === 'available' || !availability.includes(reason)).map((reason) => {
            const position = /^季集匹配[：:]\s*(\w+|未核实)$/u.exec(reason);
            if (position) {
                const known = positions[position[1]];
                return known ? `季集匹配：${known}` : item.delivery?.phase === 'completed' ? '' : '季集匹配：未核实';
            }
            return ({download_ready: '已取得下载入口', download_resolvable: '可在提交前解析下载地址'})[reason] || reason;
        }).filter(Boolean);
    }

    function renderCandidates(subscription, rows) {
        const historyOpen = elements.candidateList.querySelector('details.subscription-candidate-history')?.open || false;
        if (!rows.length) {
            elements.candidateList.replaceChildren(emptyState('search-x', '暂无有效候选', '请先执行一次媒体巡检，或等待资源站返回新资源。'));
            renderIcons(elements.candidateList);
            return;
        }
        const ready = [];
        const current = [];
        const history = [];
        rows.forEach((item) => {
            const row = node('article', 'subscription-candidate-row');
            const body = node('div', 'subscription-candidate-body');
            const top = node('div', 'subscription-candidate-top');
            top.append(node('span', 'subscription-position', candidateLabel(item)), node('span', 'subscription-candidate-site', item.site_name || item.site_id || '未知站点'));
            const available = item.status === 'available';
            const delivery = item.delivery || {};
            const deliveryView = candidateDeliveryStates[delivery.phase] || (available ? null : candidateDeliveryStates.submitted);
            if (deliveryView) {
                const locked = available ? '' : ' subscription-candidate-locked';
                top.append(node('span', `subscription-candidate-delivery is-${deliveryView.tone}${locked}`, deliveryView.label));
            }
            const title = node('strong', '', item.title || '未命名资源');
            const meta = node('div', 'subscription-candidate-meta');
            [item.size_text || formatSize(item.size_bytes), item.seeders !== null && item.seeders !== undefined ? `种子 ${item.seeders}` : '', item.published_at ? `发布 ${formatDate(item.published_at)}` : '', item.relevance_score !== null && item.relevance_score !== undefined ? `匹配 ${item.relevance_score}%` : ''].filter(Boolean).forEach((value) => meta.append(node('span', '', value)));
            body.append(top, title, meta);
            const reasons = candidateReasons(item);
            if (reasons.length) body.append(node('p', 'subscription-candidate-reason', reasons.join(' · ')));
            if (delivery.error) body.append(node('p', deliveryView?.tone === 'error' ? 'subscription-candidate-error' : 'subscription-candidate-reason', delivery.error));
            if (deliveryView?.hint) body.append(node('p', 'subscription-candidate-reason', deliveryView.hint));
            const actions = node('div', 'subscription-candidate-actions');
            if (available) {
                const target = subscription.download_target || 'guangya';
                const label = target === 'both' ? '同时发送到 qB + 光鸭' : target === 'qb' ? '发送到 qB' : '发送到光鸭';
                const button = node('button', 'rss-btn is-accent', label);
                button.type = 'button'; button.dataset.candidateId = String(item.id); button.dataset.target = target; button.prepend(icon(target === 'qb' ? 'download' : target === 'both' ? 'send' : 'cloud-download')); actions.append(button);
            } else {
                const requestId = Number(delivery.request_id || item.request_id || 0);
                const requestView = delivery.attention_cleared ? 'logs' : deliveryView?.requestView;
                if (requestView && requestId > 0) {
                    const recovery = node('a', 'rss-btn', `下载中心 · 请求 #${requestId}`);
                    recovery.href = `/downloads?view=${requestView}`;
                    recovery.prepend(icon('external-link'));
                    actions.append(recovery);
                }
            }
            row.append(body, actions);
            if (available) ready.push(row);
            else if (['completed', 'organize_skipped', 'cancelled'].includes(delivery.phase)) history.push(row);
            else current.push(row);
        });
        if (history.length) {
            const section = node('details', 'subscription-candidate-history');
            section.open = historyOpen;
            const summary = node('summary', 'subscription-candidate-row');
            const label = node('strong', '', `历史记录（${history.length}）`);
            const affordance = node('span', 'icon-action');
            affordance.setAttribute('aria-hidden', 'true');
            affordance.append(icon('chevrons-up-down'));
            summary.append(label, affordance);
            section.append(summary, ...history);
            current.push(section);
        }
        elements.candidateList.replaceChildren(...ready, ...current);
        renderIcons(elements.candidateList);
    }

    async function openCandidates(item, trigger) {
        state.candidateController?.abort();
        const controller = new AbortController();
        const requestId = state.candidateRequestId + 1;
        state.candidateRequestId = requestId;
        state.candidateController = controller;
        const subscriptionId = Number(item.id);
        state.candidateSubscriptionId = subscriptionId;
        elements.candidateTitle.textContent = `资源候选 · ${item.title || '媒体订阅'}`;
        elements.candidateHint.textContent = '优先显示可提交候选和待处理的下载。';
        elements.candidateStatus.textContent = '';
        showSkeleton(elements.candidateList, 3, 'candidate');
        openModal(elements.candidateModal, trigger);
        try {
            const rows = await apiJSON(`/api/subscriptions/media/${subscriptionId}/candidates`, {}, controller.signal);
            if (requestId !== state.candidateRequestId || state.candidateSubscriptionId !== subscriptionId) return;
            await settleSkeleton(elements.candidateList);
            if (requestId !== state.candidateRequestId || state.candidateSubscriptionId !== subscriptionId) return;
            renderCandidates(item, Array.isArray(rows) ? rows : []);
        } catch (error) {
            if (error.name === 'AbortError' || requestId !== state.candidateRequestId || state.candidateSubscriptionId !== subscriptionId) return;
            await settleSkeleton(elements.candidateList);
            if (requestId !== state.candidateRequestId || state.candidateSubscriptionId !== subscriptionId) return;
            elements.candidateList.replaceChildren(errorState(error.message, () => openCandidates(item, trigger)));
        } finally {
            if (state.candidateController === controller) state.candidateController = null;
        }
    }

    async function downloadCandidate(candidateId, target, trigger) {
        const subscriptionId = state.candidateSubscriptionId;
        if (!subscriptionId) return;
        const targetLabel = target === 'qb' ? 'qBittorrent' : target === 'both' ? 'qBittorrent + 光鸭云盘' : '光鸭云盘';
        buttonBusy(trigger, true, '提交中');
        elements.candidateStatus.textContent = '';
        try {
            const result = await apiJSON(`/api/subscriptions/media/${subscriptionId}/download`, {method: 'POST', body: JSON.stringify({candidate_id: candidateId, target})});
            const duplicate = Boolean(result.duplicate);
            const partial = result.status === 'partial';
            const manualReview = result.status === 'manual_review';
            const succeeded = Array.isArray(result.succeeded) ? result.succeeded.map(downloadTargetLabel).join('、') : '';
            const failed = Array.isArray(result.failed) ? result.failed.map(downloadTargetLabel).join('、') : '';
            const message = duplicate ? '该季集已有下载或入库任务，未重复提交。'
                : manualReview ? (result.error || '下载提交结果待核验，请先核对下载器，勿直接重复提交。')
                : partial ? `已提交：${succeeded || '部分目标'}；失败：${failed || '部分目标'}。${result.error || ''}`
                : `任务已提交到${targetLabel}。`;
            const contextActive = state.candidateSubscriptionId === subscriptionId;
            if (contextActive) elements.candidateStatus.textContent = message;
            void window.appAlert?.({
                type: duplicate ? 'info' : partial || manualReview ? 'warning' : 'success',
                title: duplicate ? '未重复提交' : manualReview ? '提交结果待核验' : partial ? '部分目标提交失败' : `已发送到${targetLabel}`,
                message,
            });
        } catch (error) {
            const duplicate = Boolean(error.payload?.duplicate);
            const message = duplicate ? '该季集已有下载或入库任务，未重复提交。' : (error.message || `发送到${targetLabel}失败`);
            if (state.candidateSubscriptionId === subscriptionId) elements.candidateStatus.textContent = message;
            void window.appAlert?.({
                type: duplicate ? 'info' : 'error',
                title: duplicate ? '未重复提交' : `发送到${targetLabel}失败`,
                message,
            });
        } finally {
            const subscription = state.media.find((item) => Number(item.id) === subscriptionId);
            const refreshes = [refreshSubscriptionViews()];
            if (subscription && state.candidateSubscriptionId === subscriptionId) {
                refreshes.push(apiJSON(`/api/subscriptions/media/${subscriptionId}/candidates`).then((rows) => {
                    if (state.candidateSubscriptionId === subscriptionId) renderCandidates(subscription, Array.isArray(rows) ? rows : []);
                }));
            }
            const refreshed = await Promise.allSettled(refreshes);
            if (refreshed.some((item) => item.status === 'rejected') && state.candidateSubscriptionId === subscriptionId) {
                elements.candidateStatus.textContent += '\n任务状态刷新失败，请刷新候选核对后再操作。';
            }
            buttonBusy(trigger, false);
        }
    }

    async function removeWatchlist(item) {
        const confirmed = await appConfirm?.({title: '取消收藏', message: `从收藏清单移除“${item.title || '该媒体'}”？已创建的媒体订阅不会被删除。`, confirmText: '取消收藏', danger: true});
        if (!confirmed) return;
        try {
            const provider = encodeURIComponent(item.provider || '');
            const mediaType = encodeURIComponent(item.media_type || '');
            const externalId = encodeURIComponent(item.external_id || '');
            await apiJSON(`/api/subscriptions/watchlist/${provider}/${mediaType}/${externalId}`, {method: 'DELETE'});
            await loadWatchlist({preserve: true});
        } catch (error) { appAlert?.({type: 'error', title: '取消收藏失败', message: error.message}); }
    }

    elements.tabs.forEach((tab, index) => {
        tab.addEventListener('click', () => activateTab(tab.dataset.subscriptionTab));
        tab.addEventListener('keydown', (event) => {
            if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
            event.preventDefault();
            let next = index;
            if (event.key === 'ArrowLeft') next = (index - 1 + elements.tabs.length) % elements.tabs.length;
            if (event.key === 'ArrowRight') next = (index + 1) % elements.tabs.length;
            if (event.key === 'Home') next = 0;
            if (event.key === 'End') next = elements.tabs.length - 1;
            activateTab(elements.tabs[next].dataset.subscriptionTab, {focus: true});
        });
    });

    elements.mediaList.addEventListener('click', (event) => {
        const button = event.target.closest('[data-media-action]');
        const card = event.target.closest('[data-subscription-id]');
        if (!button || !card) return;
        const item = state.media.find((row) => Number(row.id) === Number(card.dataset.subscriptionId));
        if (!item) return;
        const action = button.dataset.mediaAction;
        if (action === 'check') checkMedia(item, button);
        if (action === 'candidates') openCandidates(item, button);
        if (action === 'edit') openEditMedia(item, button);
        if (action === 'toggle') toggleMedia(item, button);
        if (action === 'delete') deleteMedia(item);
    });

    elements.watchlist.addEventListener('click', (event) => {
        const button = event.target.closest('[data-watch-action]');
        const card = event.target.closest('[data-provider][data-external-id][data-media-type]');
        if (!button || !card) return;
        const item = state.watchlist.find((row) => row.provider === card.dataset.provider && row.external_id === card.dataset.externalId && row.media_type === card.dataset.mediaType);
        if (!item) return;
        if (button.dataset.watchAction === 'subscribe' || button.dataset.watchAction === 'manage') openWatchlistSubscription(item, button);
        if (button.dataset.watchAction === 'remove') removeWatchlist(item);
    });

    elements.candidateList.addEventListener('click', (event) => {
        const button = event.target.closest('[data-candidate-id]');
        if (!button) return;
        downloadCandidate(Number(button.dataset.candidateId), button.dataset.target || '', button);
    });

    elements.mediaStatus.addEventListener('change', () => loadMedia({preserve: true}));
    elements.mediaRefresh.addEventListener('click', () => loadMedia({preserve: true}));
    elements.watchlistRefresh.addEventListener('click', () => loadWatchlist({preserve: true}));
    elements.runsRefresh.addEventListener('click', () => loadRuns({preserve: true}));
    elements.runsClear.addEventListener('click', clearRuns);
    elements.createMedia.addEventListener('click', () => openCreateMedia(elements.createMedia));
    elements.mediaForm.addEventListener('submit', saveMediaSubscription);
    fields.mediaType.addEventListener('change', syncMediaForm);
    fields.monitorMode.addEventListener('change', syncMediaForm);
    document.querySelectorAll('[data-media-sub-close]').forEach((button) => button.addEventListener('click', () => closeModal(elements.mediaModal)));
    document.querySelectorAll('[data-media-candidate-close]').forEach((button) => button.addEventListener('click', closeCandidateModal));
    elements.mediaModal?.addEventListener('click', (event) => { if (event.target === elements.mediaModal) closeModal(elements.mediaModal); });
    elements.candidateModal?.addEventListener('click', (event) => { if (event.target === elements.candidateModal) closeCandidateModal(); });
    document.addEventListener('keydown', (event) => {
        const modal = visibleSubscriptionModal();
        if (!modal) return;
        if (event.key === 'Tab') { trapModalFocus(event, modal); return; }
        if (event.key !== 'Escape') return;
        event.preventDefault();
        if (modal === elements.candidateModal) closeCandidateModal();
        else if (modal.id === 'subModal' && typeof window.closeSubForm === 'function') window.closeSubForm();
        else closeModal(modal);
    });

    document.addEventListener('mediaflux:rss-stats-updated', () => { void loadStats(); });

    const initialTab = window.location.hash.replace('#', '');
    activateTab(initialTab);
    delete document.documentElement.dataset.subscriptionInitialTab;
    loadStats();
})();
