// MediaFlux 媒体探索：安全 DOM 渲染、可取消请求与稳定加载状态。
(() => {
    'use strict';

    const root = document.querySelector('[data-discovery-root]');
    if (!root) return;
    const profileOnly = root.dataset.discoveryProfileHost === 'true';

    const SKELETON_DELAY_MS = 300;
    const SKELETON_MIN_VISIBLE_MS = 300;
    const RESOURCE_SKELETON_MIN_VISIBLE_MS = 300;
    const PROVIDER_LABELS = {tmdb: 'TMDB', douban: '豆瓣', bangumi: 'Bangumi', all: '综合'};
    const MEDIA_LABELS = {movie: '电影', tv: '剧集', anime: '动画', all: '全部'};
    const FALLBACK_CATEGORIES = {tmdb: 'discover', douban: 'recommend', bangumi: 'calendar'};
    const DISCOVERY_SEARCH_PATH = '/api/discovery/search';
    const INDEXER_SEARCH_PATH = '/api/indexers/search';
    const INDEXER_DOWNLOAD_PATH = '/api/indexers/download';
    const INDEXER_DOWNLOAD_BATCH_PATH = '/api/indexers/download/batch';
    const INDEXER_DOWNLOAD_RESUBMIT_PATH = '/api/indexers/download/resubmit';
    const RESOURCE_SELECTION_LIMIT = 50;
    const RESOURCE_SITE_NAMES = {
        nyaa: 'Nyaa', mikan: 'Mikan', btbtla: '综合', tpb: 'The Pirate Bay', sukebei: 'Sukebei',
    };
    const MAX_INDEXER_EVENT_CHARS = 1024 * 1024;
    const RESOURCE_TERMINAL_STATUSES = new Set(['expired', 'request_unknown', 'manual_review']);
    const RESOURCE_MANUAL_REVIEW_MESSAGE = '请核对下载列表/目标状态，必要时重新检索后人工处理';
    const DOWNLOAD_REQUEST_STATUS_LABELS = {
        pending: '等待提交',
        submitting: '提交中',
        submitted: '已提交',
        downloading: '下载中',
        completed: '已完成',
        failed: '失败',
        cancelled: '已取消',
        manual_review: '待核对',
        outcome_unknown: '待核对',
        resubmitted: '已重新提交',
    };
    const VIEW_CACHE_FRESH_MS = 120000;
    const VIEW_CACHE_LIMIT = 24;
    const SECTION_PRIMARY_CONCURRENCY = 3;
    const SECTION_BACKGROUND_CONCURRENCY = 2;
    const RESOURCE_MATCH_REASON_LABELS = {
        title_exact: '标题精确',
        title_contains: '标题包含',
        title_similar: '标题相近',
        title_weak: '弱匹配',
        year_match: '年份一致',
        year_conflict: '年份冲突',
        year_unverified: '分季或发行年份待核对',
        download_ready: '可直接下载',
        download_resolvable: '可解析下载',
        seeded: '有做种',
        recent: '近期发布',
    };
    const DIALOG_NOTICE_SUCCESS_MS = 4000;
    const RESOURCE_SORT_OPTIONS = [
        ['relevance_desc', '综合匹配：高到低'],
        ['published_desc', '发布时间：新到旧'],
        ['episode_desc', '季集号：高到低'],
        ['seeders_desc', '做种数：多到少'],
        ['size_desc', '文件大小：大到小'],
        ['size_asc', '文件大小：小到大'],
        ['source_order', '源站原始顺序'],
    ];

    function formatBytes(bytes) {
        const num = Number(bytes);
        if (!Number.isFinite(num) || num <= 0) return '';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let idx = 0;
        let val = num;
        while (val >= 1024 && idx < units.length - 1) {
            val /= 1024;
            idx += 1;
        }
        return `${val.toFixed(val >= 100 || idx === 0 ? 0 : val >= 10 ? 1 : 2)} ${units[idx]}`;
    }

    function resourceFormattedSize(sizeBytes) {
        if (!sizeBytes) return '';
        return formatBytes(sizeBytes);
    }

    const elements = {
        tabs: document.getElementById('discovery-source-tabs'),
        filters: document.getElementById('discovery-filter-region'),
        searchForm: document.getElementById('discovery-search-form'),
        searchQuery: document.getElementById('discovery-search-query'),
        searchSubmit: document.getElementById('discovery-search-submit'),
        providerStatus: document.getElementById('discovery-provider-status'),
        sections: document.getElementById('discovery-sections'),
        grid: document.getElementById('discovery-grid'),
        stage: document.getElementById('discovery-stage'),
        live: document.getElementById('discovery-live'),
        refresh: document.getElementById('discovery-refresh'),
        loadMoreRow: document.getElementById('discovery-load-more-row'),
        loadMore: document.getElementById('discovery-load-more'),
        sentinel: document.getElementById('discovery-page-sentinel'),
        dialog: document.getElementById('discovery-detail-dialog'),
        dialogBody: document.getElementById('discovery-detail-body'),
        dialogNotice: document.getElementById('discovery-dialog-notice'),
        dialogNoticeIcon: document.getElementById('discovery-dialog-notice-icon'),
        dialogNoticeTitle: document.getElementById('discovery-dialog-notice-title'),
        dialogNoticeText: document.getElementById('discovery-dialog-notice-text'),
        dialogNoticeActions: document.getElementById('discovery-dialog-notice-actions'),
        dialogNoticeClose: document.getElementById('discovery-dialog-notice-close'),
    };

    const state = {
        mode: 'sections',
        provider: 'all',
        mediaType: 'all',
        category: '',
        searchQuery: '',
        searchProviders: ['tmdb', 'douban', 'bangumi'],
        page: 1,
        hasMore: false,
        filters: {},
        filterDefinitions: [],
        sectionsData: [],
        itemsData: [],
        controller: null,
        requestId: 0,
        detailController: null,
        detailRequestId: 0,
        loading: false,
        loadingMore: false,
        observer: null,
        appendError: null,
        statusPayload: null,
        watchlistPendingKeys: new Set(),
        manualPagination: typeof window.IntersectionObserver !== 'function',
        activeCard: null,
        resourceResultsEnabled: root.dataset.resourceResultsEnabled !== 'false',
        selectedResourceIds: new Set(),
        pendingResourceSelections: new Map(),
        resourceResults: new Map(),
        activeResourceSiteId: '',
        resourceSort: 'relevance_desc',
        pendingResourceSort: '',
        resourceSourceOrder: new Map(),
        resourceSiteStatuses: [],
        resourceSearchProgress: null,
        resourceSearchContext: null,
        resourceSubmitState: new Map(),
        resourceBatchBusy: false,
        resourceBatchSummary: '',
        resourceSearchController: null,
        resourceSearchRequestId: 0,
        resourceSubmissionRequestId: 0,
        resourceSubmissionRequests: new Map(),
        pendingResourceNotifications: [],
        resourceNotificationFlushPromise: null,
        dialogCloseRequestIds: [],
        dialogNoticeTimer: null,
        detailExitInProgress: false,
    };
    const filterDefinitionsCache = new Map();
    const viewSnapshots = new Map();
    const tabLastView = new Map();
    const cardNodes = new Map();
    const renderedSections = new WeakMap();

    function node(tag, className, text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text !== undefined && text !== null) element.textContent = String(text);
        return element;
    }

    function icon(name) {
        const element = node('i');
        element.setAttribute('data-lucide', name);
        element.setAttribute('aria-hidden', 'true');
        return element;
    }

    function renderIcons(target) {
        window.renderLucideIcons?.(target || root);
    }

    function announce(message) {
        elements.live.textContent = message;
    }

    function asArray(value) {
        if (Array.isArray(value)) return value;
        return [];
    }

    function itemKey(item) {
        return [item.provider || 'unknown', item.media_type || 'unknown', item.external_id || item.id || 'unknown'].join(':');
    }

    function sortedObject(value) {
        return Object.fromEntries(Object.entries(value || {}).sort(([left], [right]) => left.localeCompare(right)));
    }

    function activeTabKey() {
        if (state.mode === 'sections') return 'sections';
        if (state.mode === 'search') return `search:${state.searchQuery}`;
        return ['items', state.provider, state.mediaType, state.category].join(':');
    }

    function activeViewKey(filters = state.filters) {
        return JSON.stringify({
            mode: state.mode,
            provider: state.provider,
            mediaType: state.mediaType,
            category: state.category,
            searchQuery: state.searchQuery,
            searchProviders: [...state.searchProviders].sort(),
            filters: sortedObject(filters),
        });
    }

    function rememberSnapshot(key, snapshot) {
        if (viewSnapshots.has(key)) viewSnapshots.delete(key);
        viewSnapshots.set(key, snapshot);
        while (viewSnapshots.size > VIEW_CACHE_LIMIT) {
            const oldest = viewSnapshots.keys().next().value;
            viewSnapshots.delete(oldest);
            tabLastView.forEach((viewKey, tabKey) => { if (viewKey === oldest) tabLastView.delete(tabKey); });
        }
    }

    function saveCurrentViewSnapshot() {
        const hasContent = state.mode === 'sections'
            ? state.sectionsData.length > 0
            : state.itemsData.length > 0 || state.statusPayload;
        if (!hasContent) return null;
        const key = activeViewKey();
        const snapshot = {
            mode: state.mode,
            provider: state.provider,
            mediaType: state.mediaType,
            category: state.category,
            searchQuery: state.searchQuery,
            page: state.page,
            hasMore: state.hasMore,
            filters: {...state.filters},
            filterDefinitions: state.filterDefinitions,
            sectionsData: state.sectionsData,
            itemsData: state.itemsData,
            appendError: state.appendError,
            statusPayload: state.statusPayload,
            savedAt: Date.now(),
            scrollY: window.scrollY,
            railOffsets: [...elements.sections.querySelectorAll('.discovery-rail')].map(rail => rail.scrollLeft),
        };
        rememberSnapshot(key, snapshot);
        tabLastView.set(activeTabKey(), key);
        return snapshot;
    }

    function restoreViewSnapshot(snapshot) {
        if (!snapshot) return false;
        state.mode = snapshot.mode;
        state.provider = snapshot.provider;
        state.mediaType = snapshot.mediaType;
        state.category = snapshot.category;
        state.searchQuery = snapshot.searchQuery;
        state.page = snapshot.page;
        state.hasMore = snapshot.hasMore;
        state.filters = {...snapshot.filters};
        state.filterDefinitions = snapshot.filterDefinitions;
        state.sectionsData = snapshot.sectionsData;
        state.itemsData = snapshot.itemsData;
        state.appendError = snapshot.appendError;
        state.statusPayload = snapshot.statusPayload;
        if (state.mode === 'sections') {
            elements.filters.replaceChildren();
            elements.filters.hidden = true;
            renderSections(state.sectionsData);
        } else {
            if (state.mode === 'items') renderFilters(state.filterDefinitions);
            else {
                elements.filters.replaceChildren();
                elements.filters.hidden = true;
            }
            renderGrid(state.itemsData, false);
        }
        elements.sections.querySelectorAll('.discovery-rail').forEach((rail, index) => {
            rail.scrollLeft = snapshot.railOffsets[index] || 0;
        });
        window.scrollTo(0, snapshot.scrollY);
        updateProviderStatus(state.statusPayload || {});
        connectInfiniteScroll();
        return true;
    }

    function restoreCachedView(key) {
        const snapshot = viewSnapshots.get(key);
        if (!snapshot) return null;
        restoreViewSnapshot(snapshot);
        return snapshot;
    }

    function snapshotIsFresh(snapshot) {
        if (!snapshot || Date.now() - snapshot.savedAt >= VIEW_CACHE_FRESH_MS) return false;
        if (snapshot.mode === 'sections' && asArray(snapshot.sectionsData).some((section) => section?.loading)) return false;
        return true;
    }

    function detailIdentityFromURL(value) {
        let url;
        try {
            url = new URL(value, window.location.origin);
        } catch (_error) {
            return null;
        }
        if (url.origin !== window.location.origin || url.pathname !== '/discovery') return null;
        const params = url.searchParams;
        const provider = String(params.get('detail_provider') || '').trim().toLowerCase();
        const mediaType = String(params.get('detail_type') || '').trim().toLowerCase();
        const externalId = String(params.get('detail_id') || '').trim();
        const resourceFocus = params.get('resource_focus') === '1';
        if (!provider && !mediaType && !externalId) return null;
        const validProvider = /^(?:tmdb|douban|bangumi)$/.test(provider);
        const validMediaType = /^(?:movie|tv)$/.test(mediaType);
        const validExternalId = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(externalId);
        if (!validProvider || !validMediaType || !validExternalId) return null;
        if (provider === 'bangumi' && mediaType !== 'tv') return null;
        if ((provider === 'tmdb' || provider === 'bangumi') && !/^\d{1,20}$/.test(externalId)) return null;
        const item = {provider, media_type: mediaType, external_id: externalId, resource_focus: resourceFocus};
        const season = params.get('season');
        const episode = params.get('episode');
        if (mediaType === 'tv' && resourceFocus && /^(?:\d{1,2}|100)$/.test(season)
            && /^(?:[1-9]\d{0,2}|1000)$/.test(episode)) {
            item.resourcePosition = {season: Number(season), episode: Number(episode)};
        }
        return item;
    }

    function detailIdentityFromLocation() {
        return detailIdentityFromURL(window.location.href);
    }

    function detailReturnLocation() {
        const params = new URLSearchParams(window.location.search);
        const query = String(params.get('return_query') || '').trim();
        if (query) {
            if (query.length > 120 || [...query].some((char) => /[\u0000-\u001f\u007f]/.test(char))) return '';
            const search = new URLSearchParams();
            search.set('q', query);
            return `/search?${search.toString()}`;
        }
        const returnTo = String(params.get('return_to') || '').trim();
        return ['/rss#media', '/rss#watchlist', '/rss#calendar'].includes(returnTo) ? returnTo : '';
    }

    function clearDetailLocation() {
        const url = new URL(window.location.href);
        let changed = false;
        ['detail_provider', 'detail_type', 'detail_id', 'return_query', 'return_to', 'resource_focus', 'season', 'episode'].forEach((key) => {
            if (url.searchParams.has(key)) {
                url.searchParams.delete(key);
                changed = true;
            }
        });
        if (!changed) return;
        window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    }

    function leaveDetailLocation() {
        if (state.detailExitInProgress) return;
        if (profileOnly) return;
        const returnTo = detailReturnLocation();
        if (!returnTo) {
            clearDetailLocation();
            return;
        }
        state.detailExitInProgress = true;
        try {
            const referrer = new URL(document.referrer || '', window.location.origin);
            if (referrer.origin === window.location.origin && referrer.pathname === '/search') {
                window.history.back();
                return;
            }
        } catch (_error) {
            // 失效或跨源 referrer 使用显式安全返回地址。
        }
        window.location.assign(returnTo);
    }

    function syncDetailCloseCopy() {
        const returnTo = detailReturnLocation();
        let label = '关闭';
        let title = '关闭';
        if (returnTo.startsWith('/search?')) {
            label = '返回搜索结果';
            title = '关闭并返回搜索结果';
        } else if (returnTo === '/rss#media') {
            label = '返回媒体追更';
            title = '关闭并返回媒体追更';
        } else if (returnTo === '/rss#watchlist') {
            label = '返回收藏清单';
            title = '关闭并返回收藏清单';
        } else if (returnTo === '/rss#calendar') {
            label = '返回追更日历';
            title = '关闭并返回追更日历';
        }
        root.querySelectorAll('[data-discovery-dialog-close]').forEach((button) => {
            button.setAttribute('aria-label', label);
            button.title = title;
        });
    }

    function providerLabel(provider) {
        return PROVIDER_LABELS[String(provider || '').toLowerCase()] || String(provider || '未知来源');
    }

    function mediaLabel(mediaType) {
        return MEDIA_LABELS[String(mediaType || '').toLowerCase()] || String(mediaType || '媒体');
    }

    function safePosterUrl(value) {
        if (!value || typeof value !== 'string') return '';
        try {
            const parsed = new URL(value, window.location.origin);
            if (parsed.origin !== window.location.origin) return '';
            return `${parsed.pathname}${parsed.search}`;
        } catch (_) {
            return '';
        }
    }

    function posterTokenFromItem(item) {
        const posterUrl = safePosterUrl(item.poster_url || '');
        const prefix = `/discovery-poster/${encodeURIComponent(item.provider || '')}/`;
        if (!posterUrl.startsWith(prefix)) return '';
        const token = posterUrl.slice(prefix.length).split('?')[0];
        return token && !token.includes('/') ? token : '';
    }

    function delay(milliseconds) {
        return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
    }

    async function keepSkeletonVisible(shownAt, requestId) {
        if (!shownAt) return requestId === state.requestId;
        const remaining = SKELETON_MIN_VISIBLE_MS - (Date.now() - shownAt);
        if (remaining > 0) await delay(remaining);
        return requestId === state.requestId;
    }

    async function responseJSON(response) {
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const error = new Error(data.error || data.detail || `请求失败 (${response.status})`);
            error.status = response.status;
            error.payload = data;
            throw error;
        }
        return data;
    }

    async function api(path, options = {}, signal) {
        const response = await fetch(path, {...options, signal});
        return responseJSON(response);
    }

    function queryString(params) {
        const search = new URLSearchParams();
        Object.entries(params).forEach(([key, value]) => {
            if (value === undefined || value === null || value === '') return;
            search.set(key, String(value));
        });
        return search.toString();
    }

    function setBusy(isBusy, preserveContent = false) {
        state.loading = isBusy;
        root.classList.toggle('is-refreshing', isBusy && preserveContent);
        elements.refresh.classList.toggle('is-loading', isBusy);
        elements.refresh.disabled = isBusy || state.loadingMore;
        elements.searchSubmit.disabled = isBusy || state.loadingMore;
        elements.refresh.setAttribute('aria-busy', String(isBusy));
        elements.searchSubmit.setAttribute('aria-busy', String(isBusy));
        elements.sections.setAttribute('aria-busy', String(isBusy));
        elements.grid.setAttribute('aria-busy', String(isBusy));
    }

    function setLoadingMore(isLoading) {
        state.loadingMore = isLoading;
        elements.loadMore.disabled = isLoading;
        elements.refresh.disabled = isLoading || state.loading;
        elements.searchSubmit.disabled = isLoading || state.loading;
        elements.loadMore.classList.toggle('is-loading', isLoading);
        const label = elements.loadMore.querySelector('span');
        if (label) label.textContent = isLoading ? '正在调取' : (state.appendError ? (state.appendError.page ? '重试当前页' : '重试下一页') : '调取下一卷');
    }

    function showPaginationControl() {
        const canPaginate = state.mode !== 'sections' && state.hasMore;
        const showManual = canPaginate && (state.manualPagination || Boolean(state.appendError));
        elements.loadMoreRow.hidden = !showManual;
        elements.sentinel.hidden = !canPaginate;
        const label = elements.loadMore.querySelector('span');
        if (label && !state.loadingMore) label.textContent = state.appendError ? (state.appendError.page ? '重试当前页' : '重试下一页') : '调取下一卷';
    }

    function disconnectInfiniteScroll() {
        if (state.observer) state.observer.disconnect();
        state.observer = null;
    }

    function connectInfiniteScroll() {
        disconnectInfiniteScroll();
        showPaginationControl();
        if (state.mode === 'sections' || !state.hasMore || state.manualPagination || state.appendError) return;
        if (typeof window.IntersectionObserver !== 'function') {
            state.manualPagination = true;
            elements.loadMoreRow.hidden = false;
            return;
        }
        const observer = new IntersectionObserver((entries) => {
            if (entries.some((entry) => entry.isIntersecting)) loadNextPage();
        }, {root: null, rootMargin: '600px 0px', threshold: 0});
        state.observer = observer;
        observer.observe(elements.sentinel);
    }

    function skeletonCard() {
        const card = node('article', 'discovery-card discovery-skeleton');
        const poster = node('div', 'discovery-poster discovery-skeleton-block');
        const copy = node('div', 'discovery-card-copy');
        copy.append(
            node('span', 'discovery-skeleton-line discovery-skeleton-line-short'),
            node('span', 'discovery-skeleton-line'),
            node('span', 'discovery-skeleton-line discovery-skeleton-line-meta'),
        );
        card.append(poster, copy);
        return card;
    }

    function showSkeleton(mode = state.mode) {
        const target = mode === 'sections' ? elements.sections : elements.grid;
        if (target.childElementCount) return false;
        target.dataset.globalSkeleton = 'true';
        const fragment = document.createDocumentFragment();
        if (mode === 'sections') {
            for (let shelfIndex = 0; shelfIndex < 2; shelfIndex += 1) {
                const shelf = node('section', 'discovery-shelf discovery-skeleton-shelf');
                const head = node('div', 'discovery-shelf-head');
                head.append(node('span', 'discovery-skeleton-line discovery-skeleton-heading'));
                const rail = node('div', 'discovery-rail');
                for (let cardIndex = 0; cardIndex < 6; cardIndex += 1) rail.append(skeletonCard());
                shelf.append(head, rail);
                fragment.append(shelf);
            }
        } else {
            for (let index = 0; index < 12; index += 1) fragment.append(skeletonCard());
        }
        target.replaceChildren(fragment);
        return true;
    }

    function clearSkeleton(mode = state.mode) {
        const target = mode === 'sections' ? elements.sections : elements.grid;
        if (target.dataset.globalSkeleton === 'true') {
            target.replaceChildren();
            delete target.dataset.globalSkeleton;
        }
    }

    function statusBadge(text, tone = '') {
        const badge = node('span', `discovery-data-badge${tone ? ` is-${tone}` : ''}`, text);
        return badge;
    }

    function searchProviderStatus(payload, previousWarnings = []) {
        const errors = asArray(payload.errors);
        const failed = errors.filter(error => !(error.affected_items > 0));
        const warnings = new Map(previousWarnings.map(error => [error.provider, error]));
        for (const error of errors) {
            if (error.affected_items > 0) warnings.set(error.provider, error);
        }
        const itemWarnings = [...warnings.values()];
        const failedProviders = [...new Set(failed.map(error => providerLabel(error.provider)))].join('、');
        if (failed.length === errors.length && failed.length && !asArray(payload.providers_succeeded).length) {
            throw new Error(`资料源暂不可用（${failedProviders}），请重试。`);
        }
        const messages = [];
        if (failedProviders) messages.push(`部分来源未完成（${failedProviders}）`);
        for (const error of itemWarnings) {
            const wait = error.retry_after > 0 ? `，请在 ${error.retry_after} 秒后重试` : '';
            messages.push(`${providerLabel(error.provider)} ${error.affected_items} 项待核验${wait}`);
        }
        if (messages.length) messages.push('结果可能不完整');
        return {
            failed,
            itemWarnings,
            health: {
                provider: 'all',
                status: messages.length ? 'degraded' : 'ready',
                message: messages.join('；'),
            },
        };
    }

    function updateProviderStatus(payload = {}) {
        const health = payload.provider_health || payload.health || payload.provider || {};
        const provider = typeof health === 'string' ? health : (health.provider || state.provider);
        const status = typeof health === 'object' ? (health.status || health.state || '') : '';
        const label = provider === 'all' ? '综合排期' : providerLabel(provider);
        let summary = `${label} · 在线`;
        let tone = 'ready';
        if (status === 'not_configured' || status === 'disabled' || health.available === false) {
            summary = `${label} · 未配置`;
            tone = 'error';
        } else if (status && !['ok', 'ready', 'healthy'].includes(status)) {
            summary = `${label} · ${health.message || status}`;
            tone = 'error';
        }
        if (payload.cached) summary += ' · 缓存数据';
        if (payload.stale) summary += ' · 数据可能过期';
        elements.providerStatus.replaceChildren(icon(tone === 'ready' ? 'radio' : 'triangle-alert'));
        elements.providerStatus.setAttribute('aria-label', summary);
        elements.providerStatus.title = summary;
        elements.providerStatus.dataset.tone = tone;
        renderIcons(elements.providerStatus);
    }

    function isTmdbConfigError(error) {
        const message = String(error?.message || error?.payload?.error || error || '');
        return message.includes('TMDB_API_KEY')
            || (error?.payload?.code === 'not_configured' && (state.provider === 'tmdb' || /tmdb/i.test(message)));
    }

    function errorPanel(error, retry) {
        const panel = node('div', 'discovery-state discovery-state-error');
        const mark = node('div', 'discovery-state-mark');
        mark.append(icon('signal-zero'));
        const copy = node('div', 'discovery-state-copy');
        copy.append(node('span', 'discovery-eyebrow', 'SOURCE INTERRUPTED'), node('h3', '', '资料源暂不可用'));
        copy.append(node('p', '', error?.message || '未能读取媒体索引，请稍后重试。'));
        if (isTmdbConfigError(error)) {
            const button = node('a', 'jump-btn discovery-retry');
            button.href = '/settings#metadata';
            button.append(icon('settings-2'), node('span', '', '去配置'));
            panel.append(mark, copy, button);
        } else {
            const button = node('button', 'jump-btn discovery-retry');
            button.type = 'button';
            button.append(icon('rotate-cw'), node('span', '', '重新连接'));
            button.addEventListener('click', retry);
            panel.append(mark, copy, button);
        }
        renderIcons(panel);
        return panel;
    }

    function emptyPanel(message = '当前条件下没有可展示的媒体条目。') {
        const panel = node('div', 'discovery-state discovery-state-empty');
        const mark = node('div', 'discovery-state-mark');
        mark.append(icon('archive-x'));
        const copy = node('div', 'discovery-state-copy');
        copy.append(node('span', 'discovery-eyebrow', 'CATALOGUE EMPTY'), node('h3', '', '资料架暂空'));
        copy.append(node('p', '', message));
        panel.append(mark, copy);
        renderIcons(panel);
        return panel;
    }

    function posterElement(item) {
        const frame = node('div', 'discovery-poster');
        const posterUrl = safePosterUrl(item.poster_url || item.poster || item.image_url || '');
        if (posterUrl) {
            const image = node('img');
            image.src = posterUrl;
            image.alt = '';
            image.width = 300;
            image.height = 450;
            image.loading = 'lazy';
            image.decoding = 'async';
            image.addEventListener('error', () => {
                image.remove();
                frame.classList.add('is-missing');
            }, {once: true});
            frame.append(image);
        } else {
            frame.classList.add('is-missing');
        }
        const source = node('span', 'discovery-source-stamp', providerLabel(item.provider));
        frame.append(source);
        if (item.rating !== undefined && item.rating !== null && item.rating !== '') {
            const rating = node('span', 'discovery-rating');
            rating.append(icon('star'), node('span', '', Number(item.rating).toFixed(1)));
            frame.append(rating);
        }
        return frame;
    }

    function cardMeta(item) {
        const parts = [];
        const year = String(item.year || '').trim();
        const releaseDate = String(item.release_date || '').trim();
        const releaseYear = releaseDate.match(/^(\d{4})(?:[-/.年]|$)/)?.[1] || '';
        if (year && year !== releaseYear) parts.push(year);
        const weekday = Number(item.weekday);
        if (Number.isInteger(weekday) && weekday >= 1 && weekday <= 7) {
            parts.push(`周${'一二三四五六日'[weekday - 1]}`);
        }
        if (releaseDate) parts.push(releaseDate);
        if (!parts.length) parts.push(mediaLabel(item.media_type));
        return parts.slice(0, 2).join(' / ');
    }

    function isWatchlisted(item) {
        return Boolean(item.in_watchlist ?? item.watchlisted ?? (item.state === 'watchlisted'));
    }

    function paintWatchlistButton(button, active) {
        const pending = state.watchlistPendingKeys.has(button.dataset.watchlistKey);
        button.disabled = pending;
        button.classList.toggle('is-pending', pending);
        button.classList.toggle('is-active', active);
        button.setAttribute('aria-pressed', String(active));
        button.title = active ? '移出探索收藏' : '加入探索收藏';
        button.setAttribute('aria-label', button.title);
        button.replaceChildren(icon(active ? 'bookmark-check' : 'bookmark'));
        renderIcons(button);
    }

    function rememberWatchlistState(item, active) {
        const key = itemKey(item);
        const update = candidate => {
            if (itemKey(candidate) !== key) return;
            candidate.in_watchlist = active;
            if ('watchlisted' in candidate) candidate.watchlisted = active;
            if (!candidate.state || candidate.state === 'none' || candidate.state === 'watchlisted') {
                candidate.state = active ? 'watchlisted' : 'none';
            }
        };
        update(item);
        // 收藏与详情日期一样回填现有模型和有界快照，不另存一套身份状态。
        for (const view of [state, ...viewSnapshots.values()]) {
            asArray(view.itemsData).forEach(update);
            asArray(view.sectionsData).forEach(section => sectionItems(section).forEach(update));
        }
        for (const entry of cardNodes.values()) update(entry.item);
        for (const button of root.querySelectorAll('[data-watchlist-key]')) {
            if (button.dataset.watchlistKey !== key) continue;
            paintWatchlistButton(button, active);
            button.closest('.discovery-card')?.classList.toggle('is-watchlisted', active);
        }
    }

    function setWatchlistPending(key, pending) {
        if (pending) state.watchlistPendingKeys.add(key);
        else state.watchlistPendingKeys.delete(key);
        for (const button of root.querySelectorAll('[data-watchlist-key]')) {
            if (button.dataset.watchlistKey !== key) continue;
            button.disabled = pending;
            button.classList.toggle('is-pending', pending);
        }
    }

    function watchlistButton(item) {
        const button = node('button', 'discovery-card-action discovery-watchlist-action');
        button.type = 'button';
        button.dataset.watchlistKey = itemKey(item);

        paintWatchlistButton(button, isWatchlisted(item));
        button.addEventListener('click', async (event) => {
            event.stopPropagation();
            const key = itemKey(item);
            if (button.disabled || state.watchlistPendingKeys.has(key)) return;
            const active = button.getAttribute('aria-pressed') === 'true';
            setWatchlistPending(key, true);
            try {
                if (active) {
                    const provider = encodeURIComponent(item.provider || '');
                    const mediaType = encodeURIComponent(item.media_type || '');
                    const externalId = encodeURIComponent(item.external_id || item.id || '');
                    await api(`/api/discovery/watchlist/${provider}/${mediaType}/${externalId}`, {method: 'DELETE'});
                } else {
                    await api('/api/discovery/watchlist', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            provider: item.provider,
                            media_type: item.media_type,
                            external_id: item.external_id || item.id,
                            title: item.title || item.name || '',
                            year: item.year || '',
                            poster_token: posterTokenFromItem(item),
                        }),
                    });
                }
                rememberWatchlistState(item, !active);
                announce(!active ? `已收藏《${item.title || '未命名媒体'}》` : `已移出《${item.title || '未命名媒体'}》`);
            } catch (error) {
                const current = error.payload?.current;
                if (error.status === 409 && error.payload?.code === 'watchlist_identity_changed' && current) {
                    item = {...item, ...current, tmdb_id: '', mapped_tmdb_id: ''};
                    button.dataset.watchlistKey = itemKey(item);
                    rememberWatchlistState(item, isWatchlisted(item));
                }
                announce(error.message || '收藏操作失败');
                window.appAlert?.({type: 'error', title: '收藏操作失败', message: error.message || '请稍后重试。'});
            } finally {
                setWatchlistPending(key, false);
            }
        });
        return button;
    }

    function createCard(item, index = 0, headingTag = 'h3') {
        const card = node('article', 'discovery-card');
        card.dataset.mediaKey = itemKey(item);
        card.style.setProperty('--discovery-order', String(Math.min(index, 10)));
        card.classList.toggle('is-watchlisted', isWatchlisted(item));

        const open = node('button', 'discovery-card-open');
        open.type = 'button';
        open.setAttribute('aria-label', `查看《${item.title || '未命名媒体'}》详情`);
        open.append(posterElement(item));

        const copy = node('div', 'discovery-card-copy');
        const sourceLine = node('div', 'discovery-card-source');
        sourceLine.append(node('span', '', cardMeta(item)), node('span', '', String(item.external_id || item.id || '—')));
        const title = node(headingTag, 'discovery-card-title', item.title || item.name || '未命名媒体');
        if (item.original_title && item.original_title !== item.title) title.title = String(item.original_title);
        const footer = node('div', 'discovery-card-footer');
        const mapping = node('span', `discovery-map-state${item.tmdb_id || item.mapped_tmdb_id ? ' is-mapped' : ''}`);
        mapping.append(icon(item.tmdb_id || item.mapped_tmdb_id ? 'link' : 'unlink'));
        mapping.append(node('span', '', item.tmdb_id || item.mapped_tmdb_id ? 'TMDB 已映射' : '待映射'));
        footer.append(mapping, watchlistButton(item));
        copy.append(sourceLine, title, footer);
        card.append(open, copy);
        open.addEventListener('click', () => openDetail(item, card));
        return card;
    }

    function releaseInactiveView() {
        (state.mode === 'sections' ? elements.grid : elements.sections).replaceChildren();
        // 只保留当前页面连接的节点，返回浏览用数据快照重建，不缓存隐藏海报。
        for (const [key, entry] of cardNodes) if (!entry.node.isConnected) cardNodes.delete(key);
        if (!state.activeCard?.isConnected) state.activeCard = null;
    }

    function reusableCard(item, index = 0, headingTag = 'h3', scope = 'grid') {
        const key = `${scope}:${itemKey(item)}`;
        const cached = cardNodes.get(key);
        if (cached?.item === item && cached.headingTag === headingTag) {
            cached.node.style.setProperty('--discovery-order', String(Math.min(index, 10)));
            return cached.node;
        }
        const card = createCard(item, index, headingTag);
        cardNodes.set(key, {item, headingTag, node: card});
        return card;
    }

    function sectionItems(section) {
        return asArray(section.items || section.results || section.data);
    }

    function createSectionShelf(section, sectionIndex) {
        const shelf = node('section', 'discovery-shelf');
        shelf.dataset.sectionKey = section.key || section.category || `section-${sectionIndex + 1}`;
        const head = node('header', 'discovery-shelf-head');
        const heading = node('div', 'discovery-shelf-heading');
        heading.append(
            node('span', 'discovery-shelf-index', String(sectionIndex + 1).padStart(2, '0')),
            node('h3', '', section.title || section.label || section.name || '媒体栏目'),
        );
        const meta = node('div', 'discovery-shelf-meta');
        meta.append(node('span', '', providerLabel(section.provider)));
        if (section.loading) meta.append(statusBadge('LOADING', 'cache'));
        if (section.cached) meta.append(statusBadge('CACHE', 'cache'));
        if (section.stale) meta.append(statusBadge('STALE', 'stale'));
        head.append(heading, meta);
        const rail = node('div', 'discovery-rail');
        const items = sectionItems(section);
        const scope = `section:${sectionIdentity(section)}`;
        if (items.length) {
            items.forEach((item, index) => rail.append(reusableCard(item, index, 'h4', scope)));
        } else if (section.loading) {
            rail.setAttribute('aria-label', `${section.title || '媒体栏目'}正在加载`);
            for (let index = 0; index < 6; index += 1) rail.append(skeletonCard());
        } else {
            rail.append(emptyPanel(section.error || '此栏目暂时没有条目。'));
        }
        shelf.append(head, rail);
        renderedSections.set(shelf, section);
        return shelf;
    }

    function renderSections(sections) {
        const previousShelves = [...elements.sections.children];
        const railOffsets = [...elements.sections.querySelectorAll('.discovery-rail')].map(rail => rail.scrollLeft);
        elements.sections.hidden = false;
        elements.grid.hidden = true;
        elements.loadMoreRow.hidden = true;
        delete elements.sections.dataset.globalSkeleton;
        const fragment = document.createDocumentFragment();
        const usable = asArray(sections).filter(Boolean);
        if (!usable.length) {
            elements.sections.replaceChildren(emptyPanel('今日排期尚未生成，或所有资料源均未配置。'));
            releaseInactiveView();
            return;
        }
        usable.forEach((section, sectionIndex) => {
            const previous = previousShelves[sectionIndex];
            fragment.append(renderedSections.get(previous) === section ? previous : createSectionShelf(section, sectionIndex));
        });
        elements.sections.replaceChildren(fragment);
        elements.sections.querySelectorAll('.discovery-rail').forEach((rail, index) => { rail.scrollLeft = railOffsets[index] || 0; });
        releaseInactiveView();
        renderIcons(elements.sections);
    }

    function mergeUniqueItems(existingItems, incomingItems) {
        const seen = new Set(asArray(existingItems).map((item) => itemKey(item)));
        const added = [];
        asArray(incomingItems).forEach((item) => {
            const key = itemKey(item);
            if (seen.has(key)) return;
            seen.add(key);
            added.push(item);
        });
        return {items: [...asArray(existingItems), ...added], added};
    }

    function renderGrid(items, append = false) {
        elements.sections.hidden = true;
        elements.grid.hidden = false;
        delete elements.grid.dataset.globalSkeleton;
        const rows = asArray(items);
        if (!append) elements.grid.replaceChildren();
        else elements.grid.querySelector('.discovery-state-empty')?.remove();
        if (!rows.length && !elements.grid.childElementCount) {
            elements.grid.append(emptyPanel(state.mode === 'search'
                ? state.statusPayload?.health?.message || '没有找到匹配的影视资料。' : undefined));
        } else {
            const fragment = document.createDocumentFragment();
            const offset = append ? elements.grid.querySelectorAll('.discovery-card:not(.discovery-skeleton)').length : 0;
            rows.forEach((item, index) => {
                fragment.append(reusableCard(item, offset + index, 'h3', 'grid'));
            });
            elements.grid.append(fragment);
        }
        releaseInactiveView();
        showPaginationControl();
        renderIcons(elements.grid);
    }

    function normalizeFilterDefinitions(payload, filterState = state.filters) {
        const source = payload.filters || payload.items || payload;
        const payloadDefaults = payload && !Array.isArray(payload)
            && typeof payload.defaults === 'object' ? payload.defaults : {};
        const sourceDefaults = source && !Array.isArray(source)
            && typeof source.defaults === 'object' ? source.defaults : {};
        const defaults = {...sourceDefaults, ...payloadDefaults};
        Object.entries(defaults).forEach(([key, value]) => {
            if (value !== '' && value != null && !(key in filterState)) filterState[key] = String(value);
        });
        if (Array.isArray(source)) return source;
        if (!source || typeof source !== 'object') return [];
        return Object.entries(source).filter(([key]) => key !== 'defaults').map(([key, value]) => {
            if (Array.isArray(value)) return {key, label: key, options: value};
            return {key, ...(value || {})};
        });
    }

    function optionValue(option) {
        return typeof option === 'object' ? (option.value ?? option.id ?? option.key ?? '') : option;
    }

    function optionLabel(option) {
        return typeof option === 'object' ? (option.label ?? option.name ?? option.title ?? optionValue(option)) : option;
    }

    function renderFilters(definitions) {
        elements.filters.replaceChildren();
        const usable = asArray(definitions).filter((definition) => definition && definition.key);
        elements.filters.hidden = !usable.length;
        usable.forEach((definition) => {
            const label = node('label', 'discovery-filter-control');
            label.append(node('span', 'discovery-filter-label', definition.label || definition.name || definition.key));
            const select = node('select', 'form-select');
            select.dataset.filterKey = definition.key;
            const anyOption = node('option', '', definition.all_label || '全部');
            anyOption.value = '';
            select.append(anyOption);
            asArray(definition.options || definition.values).forEach((option) => {
                const item = node('option', '', optionLabel(option));
                item.value = String(optionValue(option));
                select.append(item);
            });
            select.value = state.filters[definition.key] || '';
            label.classList.toggle('is-active', Boolean(select.value));
            select.addEventListener('change', async () => {
                if (state.loading || state.loadingMore) {
                    select.value = state.filters[definition.key] || '';
                    label.classList.toggle('is-active', Boolean(select.value));
                    return;
                }
                saveCurrentViewSnapshot();
                const filters = {...state.filters, [definition.key]: select.value};
                if (!select.value) delete filters[definition.key];
                label.classList.toggle('is-active', Boolean(select.value));
                const cachedSnapshot = restoreCachedView(activeViewKey(filters));
                if (cachedSnapshot && snapshotIsFresh(cachedSnapshot)) {
                    announce('已恢复最近浏览的筛选结果。');
                    return;
                }
                const loadPromise = loadActive({preserveContent: true, filters});
                const loadRequestId = state.requestId;
                const loaded = await loadPromise;
                if (!loaded && state.requestId === loadRequestId) {
                    renderFilters(state.filterDefinitions);
                }
            });
            label.append(select);
            elements.filters.append(label);
        });
    }

    function extractSections(payload) {
        if (Array.isArray(payload)) return payload;
        return asArray(payload.sections || payload.items || payload.data);
    }

    function extractItems(payload) {
        if (Array.isArray(payload)) return payload;
        return asArray(payload.items || payload.results || payload.data);
    }

    function sectionIdentity(section) {
        return [section.provider || '', section.media_type || section.mediaType || '', section.category || section.key || ''].join(':');
    }

    function mergeFailedSections(sections, previousSections) {
        const previousByKey = new Map(asArray(previousSections).map((section) => [sectionIdentity(section), section]));
        return asArray(sections).map((section) => {
            if (!section.error) return section;
            const previous = previousByKey.get(sectionIdentity(section));
            const previousItems = sectionItems(previous || {});
            if (!previousItems.length) return section;
            return {...section, items: previousItems, stale: true};
        });
    }

    function prepareSections(definitions, previousSections, preserveContent) {
        const previousByKey = new Map(asArray(previousSections).map((section) => [sectionIdentity(section), section]));
        return asArray(definitions).map((section) => {
            const hydratable = section.available !== false
                && !section.error
                && Boolean(section.provider)
                && Boolean(section.media_type || section.mediaType)
                && Boolean(section.category || section.key);
            if (!hydratable || sectionItems(section).length) return {...section, loading: false};
            const previous = preserveContent ? previousByKey.get(sectionIdentity(section)) : null;
            const previousItems = sectionItems(previous || {});
            if (previousItems.length) {
                return {...section, items: previousItems, cached: previous.cached, stale: true, loading: true};
            }
            return {...section, loading: true};
        });
    }

    function replaceSection(sections, updatedSection) {
        const identity = sectionIdentity(updatedSection);
        return asArray(sections).map((section) => (
            sectionIdentity(section) === identity ? updatedSection : section
        ));
    }

    async function hydrateSection(section, signal) {
        if (!section.loading) return section;
        const provider = section.provider;
        const mediaType = section.media_type || section.mediaType;
        const category = section.category || section.key;
        try {
            const payload = await api(`/api/discovery/items?${queryString({provider, media_type: mediaType, category, page: 1})}`, {}, signal);
            return {
                ...section,
                items: extractItems(payload),
                cached: payload.cached,
                stale: payload.stale,
                health: payload.provider_health || payload.health,
                error: '',
                loading: false,
            };
        } catch (error) {
            if (error.name === 'AbortError') throw error;
            const previousItems = sectionItems(section);
            return {
                ...section,
                items: previousItems,
                stale: previousItems.length ? true : section.stale,
                error: error.message,
                loading: false,
            };
        }
    }

    async function hydrateSectionQueue(sections, signal, {concurrency = 1, onResult = null} = {}) {
        const queue = asArray(sections).filter((section) => section?.loading);
        if (!queue.length) return [];
        const results = new Array(queue.length);
        let cursor = 0;
        const worker = async () => {
            while (cursor < queue.length) {
                if (signal.aborted) {
                    const abortError = new Error('请求已取消');
                    abortError.name = 'AbortError';
                    throw abortError;
                }
                const index = cursor;
                cursor += 1;
                const updated = await hydrateSection(queue[index], signal);
                results[index] = updated;
                if (typeof onResult === 'function') onResult(updated);
            }
        };
        const workerCount = Math.min(Math.max(1, concurrency), queue.length);
        await Promise.all(Array.from({length: workerCount}, () => worker()));
        return results;
    }

    function prioritizeBackgroundSections(sections) {
        const providerRank = {bangumi: 0, douban: 1};
        return [...asArray(sections)].sort((left, right) => {
            const leftGlobal = left.category === 'tv_global_weekly' ? 1 : 0;
            const rightGlobal = right.category === 'tv_global_weekly' ? 1 : 0;
            if (leftGlobal !== rightGlobal) return leftGlobal - rightGlobal;
            return (providerRank[left.provider] ?? 2) - (providerRank[right.provider] ?? 2);
        });
    }

    async function loadSectionMode(signal) {
        const payload = await api('/api/discovery/sections', {}, signal);
        return {payload, sections: extractSections(payload)};
    }

    async function loadFilterDefinitions(signal, filterState = state.filters) {
        const cacheKey = `${state.provider}:${state.mediaType}`;
        if (filterDefinitionsCache.has(cacheKey)) {
            return normalizeFilterDefinitions(filterDefinitionsCache.get(cacheKey), filterState);
        }
        const path = `/api/discovery/filters/${encodeURIComponent(state.provider)}/${encodeURIComponent(state.mediaType)}`;
        try {
            const payload = await api(path, {}, signal);
            filterDefinitionsCache.set(cacheKey, payload);
            return normalizeFilterDefinitions(payload, filterState);
        } catch (error) {
            if (error.name === 'AbortError') throw error;
            if (error.status === 404 || error.status === 400) {
                filterDefinitionsCache.set(cacheKey, []);
                return [];
            }
            throw error;
        }
    }

    async function loadItemsMode(signal, page, providers, filters) {
        if (state.mode === 'search') {
            const params = {
                q: state.searchQuery,
                page,
                providers: providers.join(','),
            };
            const payload = await api(`${DISCOVERY_SEARCH_PATH}?${queryString(params)}`, {}, signal);
            return {payload, items: extractItems(payload)};
        }
        const category = state.category || FALLBACK_CATEGORIES[state.provider] || 'popular';
        const params = {
            provider: state.provider,
            media_type: state.mediaType,
            category,
            page,
            ...filters,
        };
        const payload = await api(`/api/discovery/items?${queryString(params)}`, {}, signal);
        return {payload, items: extractItems(payload)};
    }

    async function loadActive({
        preserveContent = false,
        append = false,
        // 整表刷新统一从首页重建；只有追加请求显式携带续页及失败来源。
        requestedPage = 1,
        filters: requestFilters = {...state.filters},
    } = {}) {
        const searchRetry = append && state.mode === 'search' && state.appendError?.page === requestedPage ? state.appendError : null;
        const requestId = state.requestId + 1;
        state.requestId = requestId;
        state.controller?.abort();
        disconnectInfiniteScroll();
        const controller = new AbortController();
        state.controller = controller;
        const hasContent = state.mode === 'sections'
            ? state.sectionsData.length > 0
            : state.itemsData.length > 0 || Boolean(elements.grid.querySelector('.discovery-card'));
        const shouldPreserve = preserveContent && hasContent;
        let skeletonShownAt = 0;
        const skeletonTimer = window.setTimeout(() => {
            if (!shouldPreserve && requestId === state.requestId) {
                if (showSkeleton(state.mode)) skeletonShownAt = Date.now();
            }
        }, SKELETON_DELAY_MS);
        setBusy(true, shouldPreserve);
        announce(shouldPreserve ? '正在更新探索内容，现有内容将保留。' : '正在读取探索内容。');

        try {
            if (state.mode === 'sections') {
                elements.filters.replaceChildren();
                elements.filters.hidden = true;
                const {payload, sections: definitions} = await loadSectionMode(controller.signal);
                if (!(await keepSkeletonVisible(skeletonShownAt, requestId))) return false;
                const preparedSections = prepareSections(definitions, state.sectionsData, shouldPreserve);
                state.sectionsData = preparedSections;
                state.hasMore = false;
                state.appendError = null;
                state.statusPayload = payload;
                renderSections(preparedSections);
                updateProviderStatus(payload);

                const applySectionResult = (updatedSection) => {
                    if (requestId !== state.requestId || controller.signal.aborted) return;
                    state.sectionsData = replaceSection(state.sectionsData, updatedSection);
                    renderSections(state.sectionsData);
                    saveCurrentViewSnapshot();
                };
                const primarySections = preparedSections.filter((section) => section.loading && section.provider === 'tmdb');
                await hydrateSectionQueue(primarySections, controller.signal, {
                    concurrency: SECTION_PRIMARY_CONCURRENCY,
                    onResult: applySectionResult,
                });
                if (requestId !== state.requestId) return false;
                saveCurrentViewSnapshot();

                const primaryKeys = new Set(primarySections.map((section) => sectionIdentity(section)));
                const backgroundSections = prioritizeBackgroundSections(
                    preparedSections.filter((section) => section.loading && !primaryKeys.has(sectionIdentity(section))),
                );
                if (backgroundSections.length) {
                    void hydrateSectionQueue(backgroundSections, controller.signal, {
                        concurrency: SECTION_BACKGROUND_CONCURRENCY,
                        onResult: applySectionResult,
                    }).then(() => {
                        if (requestId !== state.requestId || controller.signal.aborted) return;
                        saveCurrentViewSnapshot();
                        announce(`已更新 ${state.sectionsData.length} 个放映栏目。`);
                    }).catch((error) => {
                        if (error.name !== 'AbortError' && requestId === state.requestId) {
                            announce(error.message || '部分放映栏目更新失败。');
                        }
                    });
                    announce(`首屏栏目已就绪，其余 ${backgroundSections.length} 个栏目正在后台更新。`);
                } else {
                    announce(`已更新 ${state.sectionsData.length} 个放映栏目。`);
                }
            } else {
                let definitionsPromise = Promise.resolve(null);
                if (!append && state.mode === 'items' && !state.filterDefinitions.length) {
                    definitionsPromise = loadFilterDefinitions(controller.signal, requestFilters);
                } else if (!append && state.mode === 'search') {
                    elements.filters.replaceChildren();
                    elements.filters.hidden = true;
                }
                const itemsPromise = loadItemsMode(controller.signal, requestedPage, searchRetry?.providers ?? state.searchProviders, requestFilters);
                const [definitions, itemResult] = await Promise.all([definitionsPromise, itemsPromise]);
                if (!(await keepSkeletonVisible(skeletonShownAt, requestId))) return false;
                state.filters = requestFilters;
                if (definitions) {
                    state.filterDefinitions = definitions;
                    renderFilters(definitions);
                }
                const {payload, items} = itemResult;
                const searchStatus = state.mode === 'search'
                    ? searchProviderStatus(payload, append ? state.statusPayload?.itemWarnings : undefined)
                    : null;
                state.statusPayload = searchStatus ?? payload;
                // 页码只随已接纳的结果提交，取消或失败的请求不能推进缓存进度。
                state.page = requestedPage;
                state.hasMore = Boolean(payload.has_more ?? payload.hasMore) || Boolean(searchRetry?.hasMore);
                // 页级故障留在本页重试，条目待核验只作提示，不阻塞续页。
                state.appendError = searchStatus?.failed.length
                    ? Object.assign(new Error(state.statusPayload.health.message), {
                        page: state.page,
                        providers: searchStatus.failed.map(error => error.provider),
                        hasMore: state.hasMore,
                    }) : null;
                state.hasMore ||= Boolean(state.appendError);
                if (append) {
                    const merged = mergeUniqueItems(state.itemsData, items);
                    state.itemsData = merged.items;
                    renderGrid(merged.added, true);
                } else {
                    state.itemsData = mergeUniqueItems([], items).items;
                    renderGrid(state.itemsData, false);
                }
                updateProviderStatus(state.statusPayload);
                if (state.mode === 'search') {
                    const warning = state.statusPayload.health.message;
                    announce(`已读取 ${state.itemsData.length} 条影视搜索记录。${warning ? ` ${warning}。` : ''}`);
                } else {
                    announce(`已读取 ${state.itemsData.length} 条${providerLabel(state.provider)}${mediaLabel(state.mediaType)}记录。`);
                }
                saveCurrentViewSnapshot();
            }
            return true;
        } catch (error) {
            if (error.name === 'AbortError') return false;
            if (!(await keepSkeletonVisible(skeletonShownAt, requestId))) return false;
            const target = state.mode === 'sections' ? elements.sections : elements.grid;
            if (append) {
                state.appendError = searchRetry || error;
            } else if (!shouldPreserve) {
                delete target.dataset.globalSkeleton;
                target.replaceChildren(errorPanel(error, () => loadActive()));
                releaseInactiveView();
            }
            elements.sections.hidden = state.mode !== 'sections';
            elements.grid.hidden = state.mode === 'sections';
            updateProviderStatus({health: {provider: state.provider, status: 'error', message: append ? '下一页中断' : '连接中断'}});
            announce(error.message || '探索内容读取失败。');
            return false;
        } finally {
            window.clearTimeout(skeletonTimer);
            if (requestId === state.requestId) {
                clearSkeleton(state.mode);
                setBusy(false, false);
                connectInfiniteScroll();
            }
        }
    }

    function detailField(label, value) {
        const row = node('div', 'discovery-detail-field');
        row.append(node('dt', '', label), node('dd', '', value || '—'));
        return row;
    }

    function mappingCandidate(candidate, item, card) {
        const row = node('div', 'discovery-map-candidate');
        const copy = node('div');
        copy.append(node('strong', '', candidate.title || candidate.name || '未命名候选'));
        const meta = [candidate.year, candidate.media_type && mediaLabel(candidate.media_type), candidate.score !== undefined ? `匹配 ${Math.round(Number(candidate.score) * (Number(candidate.score) <= 1 ? 100 : 1))}%` : ''].filter(Boolean).join(' / ');
        copy.append(node('span', '', meta));
        const confirm = node('button', 'jump-btn', '确认映射');
        confirm.type = 'button';
        confirm.addEventListener('click', async () => {
            const candidateButtons = [...elements.dialogBody.querySelectorAll('.discovery-map-candidate button')];
            const mappingRequestId = state.detailRequestId;
            const signal = state.detailController?.signal;
            candidateButtons.forEach((button) => { button.disabled = true; });
            let saved = false;
            try {
                const payload = await api('/api/discovery/map', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        provider: item.provider,
                        media_type: item.media_type,
                        external_id: item.external_id || item.id,
                        title: item.title || item.name || '',
                        year: item.year || '',
                        tmdb_id: candidate.tmdb_id || candidate.id,
                        tmdb_title: candidate.title || candidate.name || '',
                        tmdb_year: candidate.year || '',
                    }),
                }, signal);
                if (mappingRequestId !== state.detailRequestId) return;
                item.tmdb_id = payload.tmdb_id || candidate.tmdb_id || candidate.id;
                const mapState = card?.querySelector('.discovery-map-state');
                mapState?.classList.add('is-mapped');
                mapState?.replaceChildren(icon('link'), node('span', '', 'TMDB 已映射'));
                renderIcons(mapState);
                announce(`已确认《${item.title || '媒体'}》的 TMDB 映射。`);
                saved = true;
                closeDetailDialog();
            } catch (error) {
                if (error.name !== 'AbortError' && mappingRequestId === state.detailRequestId) {
                    window.appAlert?.({type: 'error', title: '映射失败', message: error.message || '无法保存映射。'});
                }
            } finally {
                if (!saved) candidateButtons.forEach((button) => { button.disabled = false; });
            }
        });
        row.append(copy, confirm);
        return row;
    }

    async function loadMappingCandidates(item, detail, signal) {
        if (item.provider === 'tmdb') {
            return {tmdb_id: String(item.external_id || item.id || ''), confirmed: true, candidates: []};
        }
        return api('/api/discovery/map', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                provider: item.provider,
                media_type: item.media_type,
                external_id: item.external_id || item.id,
                title: detail.title || item.title || item.name || '',
                year: detail.year || item.year || '',
            }),
        }, signal);
    }

    function resourceSearchPayload(item, detail = {}, page = 1, sortMode = state.resourceSort) {
        const title = String(detail.title || item.title || item.name || '').trim();
        const originalTitle = String(
            detail.original_title || detail.original_name || item.original_title || item.original_name || '',
        ).trim();
        const englishTitle = String(detail.english_title || item.english_title || '').trim();
        const aliases = [...asArray(detail.aliases), ...asArray(item.aliases)]
            .map((value) => String(value || '').trim())
            .filter(Boolean)
            .filter((value, index, values) => values.findIndex((candidate) => {
                return candidate.toLocaleLowerCase() === value.toLocaleLowerCase();
            }) === index)
            .slice(0, 8);
        return {
            title,
            original_title: originalTitle,
            english_title: englishTitle,
            aliases,
            year: detail.year || item.year || null,
            media_type: detail.media_type || item.media_type || '',
            ...item.resourcePosition,
            sort_mode: sortMode,
            page,
        };
    }

    function resourceSearchLabel(item, detail = {}) {
        const payload = resourceSearchPayload(item, detail);
        return [payload.title, payload.year].filter(Boolean).join(' · ');
    }

    function resourceMetric(label, value, iconName = '', customClass = '') {
        if (value === undefined || value === null || value === '') return null;
        const item = node('span', `discovery-resource-metric ${customClass}`.trim());
        if (iconName) item.append(icon(iconName));
        const text = label ? `${label} ${value}` : String(value);
        item.append(node('span', '', text));
        return item;
    }

    function resourcePositionLabel(result) {
        const season = resourceKnownNumber(result?.season);
        const episode = resourceKnownNumber(result?.episode);
        const episodeEnd = resourceKnownNumber(result?.episode_end);
        if (season === null && episode === null) return '';
        if (season === 0) {
            if (episode === null) return 'Specials';
            return `SP${String(episode).padStart(2, '0')}`;
        }
        const seasonText = season === null ? '' : `S${String(season).padStart(2, '0')}`;
        if (episode === null) return seasonText;
        const episodeText = `E${String(episode).padStart(2, '0')}`;
        const rangeText = episodeEnd !== null && episodeEnd > episode
            ? `-E${String(episodeEnd).padStart(2, '0')}`
            : '';
        return `${seasonText}${episodeText}${rangeText}`;
    }

    function resourcePublishedLabel(value) {
        const timestamp = Date.parse(String(value || ''));
        if (!Number.isFinite(timestamp)) return '';
        return new Intl.DateTimeFormat('zh-CN', {
            year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', hour12: false,
        }).format(new Date(timestamp)).replace(/\//g, '-');
    }

    function isDownloadableResult(result) {
        return Boolean(result?.result_id) && result.download_state !== 'unavailable';
    }

    function cancelResourceSearch() {
        state.resourceSearchController?.abort();
        state.resourceSearchController = null;
        state.resourceSearchRequestId += 1;
    }

    function beginResourceSearch() {
        state.resourceSearchController?.abort();
        const controller = new AbortController();
        const resourceSearchRequestId = state.resourceSearchRequestId + 1;
        state.resourceSearchRequestId = resourceSearchRequestId;
        state.resourceSearchController = controller;
        return {controller, resourceSearchRequestId};
    }

    function resourceSearchIsCurrent(resourceSearchRequestId, detailRequestId) {
        if (resourceSearchRequestId !== state.resourceSearchRequestId) return false;
        if (detailRequestId !== state.detailRequestId) return false;
        return !state.resourceSearchController?.signal.aborted;
    }

    function clearDialogNotificationTimer() {
        if (state.dialogNoticeTimer !== null) {
            window.clearTimeout(state.dialogNoticeTimer);
            state.dialogNoticeTimer = null;
        }
    }

    function hideDialogNotification() {
        clearDialogNotificationTimer();
        elements.dialogNoticeActions.replaceChildren();
        elements.dialogNoticeActions.hidden = true;
        elements.dialogNotice.hidden = true;
    }

    function showDialogNotification(notification) {
        const type = ['success', 'warning', 'error', 'info'].includes(notification.type) ? notification.type : 'info';
        const icons = {success: 'circle-check-big', warning: 'triangle-alert', error: 'circle-x', info: 'info'};
        clearDialogNotificationTimer();
        elements.dialogNotice.className = `discovery-dialog-notice is-${type}`;
        elements.dialogNotice.setAttribute('role', type === 'error' ? 'alert' : 'status');
        elements.dialogNoticeTitle.textContent = notification.title || '下载状态';
        elements.dialogNoticeText.textContent = notification.message || '';
        elements.dialogNoticeIcon.replaceChildren(icon(icons[type]));
        const actions = asArray(notification.actions).filter((action) => action?.label);
        elements.dialogNoticeActions.replaceChildren();
        actions.forEach((action) => {
            const control = node(
                action.href ? 'a' : 'button',
                `discovery-dialog-notice-action${action.primary ? ' is-primary' : ''}`,
                action.label,
            );
            if (action.href) {
                control.href = action.href;
            } else {
                control.type = 'button';
                control.addEventListener('click', () => {
                    Promise.resolve(action.onClick?.(control)).catch(() => {});
                });
            }
            elements.dialogNoticeActions.append(control);
        });
        elements.dialogNoticeActions.hidden = actions.length === 0;
        elements.dialogNotice.hidden = false;
        renderIcons(elements.dialogNotice);
        if (notification.type === 'success' && actions.length === 0) {
            state.dialogNoticeTimer = window.setTimeout(hideDialogNotification, DIALOG_NOTICE_SUCCESS_MS);
        }
    }

    function resetResourceState() {
        cancelResourceSearch();
        hideDialogNotification();
        state.selectedResourceIds.clear();
        state.pendingResourceSelections.clear();
        state.resourceResults.clear();
        state.activeResourceSiteId = '';
        state.resourceSort = 'relevance_desc';
        state.pendingResourceSort = '';
        state.resourceSourceOrder.clear();
        state.resourceSiteStatuses = [];
        state.resourceSearchProgress = null;
        state.resourceSearchContext = null;
        state.resourceSubmitState.clear();
        state.resourceBatchBusy = false;
        state.resourceBatchSummary = '';
    }

    function resourceSelectionLimitMessage() {
        return `最多选择 ${RESOURCE_SELECTION_LIMIT} 项`;
    }

    function dialogIsOpen() {
        return Boolean(elements.dialog.open || elements.dialog.hasAttribute('open'));
    }

    function renderResourceNotice(notification) {
        const notice = elements.dialogBody.querySelector('[data-resource-notice]');
        if (!notice) return false;
        notice.hidden = false;
        notice.className = `discovery-resource-notice is-${notification.type || 'info'}`;
        notice.setAttribute('role', notification.type === 'error' ? 'alert' : 'status');
        notice.toggleAttribute('data-resource-sort-error', Boolean(notification.sortError));
        notice.textContent = notification.message || '';
        notice.title = notice.textContent;
        return true;
    }

    async function flushPendingResourceNotifications() {
        if (dialogIsOpen() || !state.pendingResourceNotifications.length) return;
        if (state.resourceNotificationFlushPromise) return state.resourceNotificationFlushPromise;
        const flushPromise = (async () => {
            while (state.pendingResourceNotifications.length && !dialogIsOpen()) {
                const notification = state.pendingResourceNotifications.shift();
                try {
                    await window.appAlert?.(notification);
                } catch (_) {
                    // 全局通知失败不应阻断后续 FIFO 项。
                }
            }
        })();
        state.resourceNotificationFlushPromise = flushPromise;
        try {
            await flushPromise;
        } finally {
            if (state.resourceNotificationFlushPromise === flushPromise) {
                state.resourceNotificationFlushPromise = null;
            }
            if (state.pendingResourceNotifications.length && !dialogIsOpen()) {
                void flushPendingResourceNotifications();
            }
        }
    }

    function resourceSubmissionContextActive(submission) {
        return submission.detailRequestId === state.detailRequestId
            && dialogIsOpen()
            && Boolean(elements.dialogBody.querySelector('[data-discovery-resource-panel]'));
    }

    function notifyResourceCompletion(notification, submission) {
        if (resourceSubmissionContextActive(submission)) {
            renderResourceNotice(notification);
            showDialogNotification(notification);
            announce(notification.message);
            return;
        }
        state.pendingResourceNotifications.push(notification);
        if (!dialogIsOpen()) void flushPendingResourceNotifications();
    }

    function beginResourceSubmission(detailRequestId, resourceKeys) {
        const requestId = state.resourceSubmissionRequestId + 1;
        state.resourceSubmissionRequestId = requestId;
        const submission = {
            requestId,
            detailRequestId,
            resourceKeys: new Set(resourceKeys),
        };
        state.resourceSubmissionRequests.set(requestId, submission);
        return submission;
    }

    function resourceResultSubmitting(resultId) {
        const key = resourceResultKey(resultId);
        return [...state.resourceSubmissionRequests.values()].some((submission) => {
            return submission.detailRequestId === state.detailRequestId && submission.resourceKeys.has(key);
        });
    }

    function uniqueResourceResults(results) {
        const unique = new Map();
        asArray(results).forEach((result) => {
            const resultId = String(result?.result_id || '');
            if (resultId && !unique.has(resultId)) unique.set(resultId, result);
        });
        return [...unique.values()];
    }

    function resourceSiteKey(result) {
        return String(result?.site_id || result?.site_name || '');
    }

    function resourceKnownNumber(value) {
        if (value === null || value === undefined || value === '') return null;
        const number = Number(value);
        return Number.isFinite(number) && number >= 0 ? number : null;
    }

    function compareKnownNumbers(left, right, direction = 'desc') {
        const a = resourceKnownNumber(left);
        const b = resourceKnownNumber(right);
        if (a === null && b === null) return 0;
        if (a === null) return 1;
        if (b === null) return -1;
        return direction === 'asc' ? a - b : b - a;
    }

    function compareResourcePublished(left, right) {
        const parse = (value) => {
            const timestamp = Date.parse(String(value || ''));
            return Number.isFinite(timestamp) ? timestamp : null;
        };
        const a = parse(left);
        const b = parse(right);
        if (a === null && b === null) return 0;
        if (a === null) return 1;
        if (b === null) return -1;
        return b - a;
    }

    function compareResourceEpisode(left, right) {
        const seasonOrder = compareKnownNumbers(left.season, right.season, 'desc');
        if (seasonOrder) return seasonOrder;
        const leftEnd = left.episode_end ?? left.episode;
        const rightEnd = right.episode_end ?? right.episode;
        const episodeEndOrder = compareKnownNumbers(leftEnd, rightEnd, 'desc');
        if (episodeEndOrder) return episodeEndOrder;
        return compareKnownNumbers(left.episode, right.episode, 'desc');
    }

    function compareResourceResults(left, right) {
        // 身份匹配优先级来自后端同一评分规则；发布时间/体积等只在同级内排序。
        const identityOrder = state.resourceSort === 'source_order' ? 0
            : (left.match_priority ?? 1) - (right.match_priority ?? 1);
        if (identityOrder) return identityOrder;
        let order = 0;
        if (state.resourceSort === 'relevance_desc') order = compareKnownNumbers(left.relevance_score, right.relevance_score, 'desc');
        else if (state.resourceSort === 'published_desc') order = compareResourcePublished(left.published_at, right.published_at);
        else if (state.resourceSort === 'episode_desc') order = compareResourceEpisode(left, right);
        else if (state.resourceSort === 'seeders_desc') order = compareKnownNumbers(left.seeders, right.seeders, 'desc');
        else if (state.resourceSort === 'size_desc') order = compareKnownNumbers(left.size_bytes, right.size_bytes, 'desc');
        else if (state.resourceSort === 'size_asc') order = compareKnownNumbers(left.size_bytes, right.size_bytes, 'asc');
        if (order) return order;
        return (state.resourceSourceOrder.get(left.result_id) ?? Number.MAX_SAFE_INTEGER)
            - (state.resourceSourceOrder.get(right.result_id) ?? Number.MAX_SAFE_INTEGER);
    }

    function sortedResourceResults(results = [...state.resourceResults.values()]) {
        return [...results].sort(compareResourceResults);
    }

    function visibleResourceResults() {
        const results = [...state.resourceResults.values()];
        const filtered = !state.activeResourceSiteId
            ? results
            : results.filter((result) => resourceSiteKey(result) === state.activeResourceSiteId);
        return sortedResourceResults(filtered);
    }

    function syncResourceSiteFilterControls() {
        elements.dialogBody.querySelectorAll('[data-resource-site-filter]').forEach((button) => {
            const siteId = button.dataset.resourceSiteFilter || '';
            const active = siteId === state.activeResourceSiteId;
            button.classList.toggle('is-active', active);
            button.setAttribute('aria-pressed', String(active));
        });
    }

    function renderResourceResultsList(updatedIds = new Set()) {
        const list = elements.dialogBody?.querySelector('[data-discovery-resource-list]');
        if (!list) return;
        const currentRows = [...list.querySelectorAll('[data-resource-result-id]')];
        const existingRows = new Map(currentRows.map((row) => [row.dataset.resourceResultId || '', row]));
        const focused = list.contains(document.activeElement) ? document.activeElement : null;
        const anchor = focused?.closest('[data-resource-result-id]');
        const anchorTop = anchor?.getBoundingClientRect().top;
        const sorted = sortedResourceResults();
        if (state.resourceResults.size) list.querySelector('[data-resource-search-empty]')?.remove();
        const orderedRows = sorted.map((result) => {
            const row = existingRows.get(result.result_id);
            if (row && updatedIds.has(result.result_id)) updateResourceRowContent(row, result);
            return row || resourceRow(result);
        });
        const rowsChanged = currentRows.length !== orderedRows.length
            || orderedRows.some((row, index) => row !== currentRows[index]);
        if (rowsChanged && orderedRows.length) {
            list.replaceChildren(...orderedRows);
            renderIcons(list);
        } else if (updatedIds.size) {
            renderIcons(list);
        }
        if (focused?.isConnected && anchor?.isConnected) {
            focused.focus({preventScroll: true});
            elements.dialogBody.scrollTop += anchor.getBoundingClientRect().top - anchorTop;
        }
        const rows = [...list.querySelectorAll('[data-resource-result-id]')];
        const visibleIds = new Set(visibleResourceResults().map((result) => result.result_id));
        rows.forEach((row) => {
            row.hidden = !visibleIds.has(row.dataset.resourceResultId || '');
        });
        list.querySelector('[data-resource-filter-empty]')?.remove();
        if (!state.resourceResults.size) {
            const empty = emptyPanel(resourceSearchEmptyMessage());
            empty.dataset.resourceSearchEmpty = 'true';
            list.replaceChildren(empty);
        } else if (!visibleIds.size) {
            const empty = emptyPanel('当前站点暂无匹配资源，请切换其他站点或查看全部。');
            empty.dataset.resourceFilterEmpty = 'true';
            list.append(empty);
        }
        syncResourceSiteFilterControls();
        syncResourceHeadTitle();
    }

    async function setResourceSort(sort) {
        const next = RESOURCE_SORT_OPTIONS.some(([value]) => value === sort) ? sort : 'relevance_desc';
        const context = state.resourceSearchContext;
        if (!context) return;
        if (next === state.resourceSort) {
            if (state.pendingResourceSort) {
                state.pendingResourceSort = '';
                cancelResourceSearch();
                clearResourceSortNotice();
                syncResourcePagination();
            }
            return;
        }
        // 源站可能先按排序截断再分页，排序与站点游标必须由同一个第一页提交。
        state.pendingResourceSort = next;
        await loadResources(context.item, context.detail, context.detailRequestId, {sortMode: next});
    }

    function clearResourceSortNotice() {
        const notice = elements.dialogBody.querySelector('[data-resource-sort-error]');
        if (notice) notice.hidden = true;
    }

    function syncResourcePagination() {
        const pagination = elements.dialogBody.querySelector('[data-resource-pagination]');
        const button = pagination?.querySelector('.discovery-resource-load-more');
        if (!button) return;
        pagination.hidden = !(state.pendingResourceSort || resourceNextPage().siteIds.length);
        button.disabled = false;
        button.textContent = state.pendingResourceSort ? '重试排序' : '加载更多资源';
    }

    function setActiveResourceSite(siteId) {
        const normalized = String(siteId || '');
        state.activeResourceSiteId = normalized === state.activeResourceSiteId ? '' : normalized;
        state.resourceBatchSummary = '';
        renderResourceResultsList();
        syncResourceControls();
    }

    function setResourceSelected(resultId, selected) {
        if (!resultId) return false;
        if (!selected) {
            state.selectedResourceIds.delete(resultId);
            return true;
        }
        if (state.selectedResourceIds.has(resultId)) return true;
        if (state.selectedResourceIds.size + state.pendingResourceSelections.size >= RESOURCE_SELECTION_LIMIT) {
            const message = resourceSelectionLimitMessage();
            renderResourceNotice({type: 'warning', message});
            announce(message);
            return false;
        }
        state.selectedResourceIds.add(resultId);
        return true;
    }

    function resourceStatusLabel(submitState) {
        if (!submitState) return '';
        if (submitState.status === 'submitting') return submitState.message || '正在提交资源…';
        if (submitState.status === 'request_unknown') {
            return '提交状态未知，先核对下载列表；不要直接重复提交';
        }
        if (submitState.status === 'expired') return '资源结果已过期，请刷新或重新检索';
        if (submitState.duplicate) {
            if (submitState.can_resubmit) return '已有历史任务，可重新提交';
            return submitState.error || '任务正在处理';
        }
        if (submitState.status === 'partial') {
            const partialSuccessLabel = '部分成功：';
            const partialFailedLabel = '；失败：';
            const failureReason = String(submitState.error || '').trim();
            return `${partialSuccessLabel}${asArray(submitState.succeeded).join(' + ') || '—'}`
                + `${partialFailedLabel}${asArray(submitState.failed).join(' + ') || '—'}`
                + (failureReason ? `；${failureReason}` : '')
                + `；${RESOURCE_MANUAL_REVIEW_MESSAGE}`;
        }
        if (submitState.ok) {
            const destinations = asArray(submitState.submitted_targets).length
                ? asArray(submitState.submitted_targets)
                : asArray(submitState.succeeded);
            return destinations.length ? `已提交：${destinations.join(' + ')}` : '资源提交成功';
        }
        return `${submitState.error || '资源提交失败'}；${RESOURCE_MANUAL_REVIEW_MESSAGE}`;
    }

    function downloadRequestStatusLabel(status) {
        const normalized = String(status || '').trim().toLowerCase();
        return DOWNLOAD_REQUEST_STATUS_LABELS[normalized] || '';
    }

    async function resubmitResourceRequest(resourceKey, item, target, label, control) {
        if (!resourceKey || !item?.request_id || !target) return;
        const previous = state.resourceSubmitState.get(resourceKey) || item;
        const submission = beginResourceSubmission(state.detailRequestId, [resourceKey]);
        control.disabled = true;
        control.textContent = '提交中';
        control.setAttribute('aria-busy', 'true');
        let payload;
        let responseReceived;
        try {
            try {
                payload = await api(INDEXER_DOWNLOAD_RESUBMIT_PATH, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({request_id: item.request_id, target}),
                });
                responseReceived = typeof payload?.ok === 'boolean';
            } catch (error) {
                payload = {...error.payload, error: error.payload?.error || error.message};
                responseReceived = typeof payload.ok === 'boolean' || (error.status >= 400 && error.status < 500);
            }
            const next = resourceSubmissionState(
                {...payload, result_id: item.result_id},
                responseReceived,
                previous,
            );
            const complete = isCompleteResourceSuccess(next);
            const titles = {partial: '重新提交部分完成', manual_review: '重新提交待核对', request_unknown: '重新提交状态未知'};
            const warningTitle = titles[next.status];
            const message = [next.request_id ? `请求 #${next.request_id}` : '', complete ? label : resourceStatusLabel(next)]
                .filter(Boolean).join(' · ');
            const notification = next.duplicate ? resourceDuplicateNotification(resourceKey, next, target, label) : {
                type: complete ? 'success' : warningTitle ? 'warning' : 'error',
                title: complete ? '已重新提交' : warningTitle || '重新提交失败',
                message,
                actions: next.request_id || warningTitle ? [{label: '查看任务', href: '/downloads'}] : [],
            };
            if (resourceSubmissionContextActive(submission)) {
                state.resourceSubmitState.set(resourceKey, next);
                syncResourceControls();
            }
            notifyResourceCompletion(notification, submission);
        } finally {
            state.resourceSubmissionRequests.delete(submission.requestId);
            if (dialogIsOpen()) syncResourceControls();
        }
    }

    function resourceDuplicateNotification(resourceKey, item, target, label) {
        const existingStatus = String(item?.existing_status || '').trim().toLowerCase();
        const statusLabel = downloadRequestStatusLabel(existingStatus);
        const requestId = Number.parseInt(item?.request_id || 0, 10) || 0;
        const active = ['pending', 'submitting', 'submitted', 'downloading'].includes(existingStatus);
        const canResubmit = Boolean(item?.can_resubmit && requestId);
        const message = [requestId ? `请求 #${requestId}` : '', statusLabel]
            .filter(Boolean)
            .join(' · ') || resourceStatusLabel(item);
        const actions = requestId ? [{label: '查看任务', href: '/downloads'}] : [];
        if (canResubmit) {
            const resubmitTarget = item.resubmit_target || target;
            actions.push({
                label: '重新提交',
                primary: true,
                onClick: (control) => resubmitResourceRequest(
                    resourceKey,
                    item,
                    resubmitTarget,
                    label,
                    control,
                ),
            });
        }
        return {
            type: 'warning',
            title: canResubmit ? '已有历史任务'
                : active ? '任务正在处理'
                    : existingStatus === 'manual_review' || existingStatus === 'outcome_unknown'
                        ? '等待核对' : '该资源已提交',
            message,
            actions,
        };
    }

    function syncDialogHeader(item = null, detail = null, isResourceMode = false) {
        const head = elements.dialog?.querySelector('.discovery-dialog-head > div');
        if (!head) return;
        head.replaceChildren();
        if (isResourceMode && (item || detail)) {
            const mediaType = detail?.media_type || item?.media_type;
            const mediaTypeLabel = mediaLabel(mediaType);
            const eyebrowText = `CATALOGUE RECORD / 媒体档案 / ${mediaTypeLabel ? `${mediaTypeLabel}资源检索` : '资源检索'}`;
            const eyebrow = node('span', 'discovery-eyebrow', eyebrowText);
            const mainTitle = detail?.title || item?.title || '未命名媒体';
            const year = detail?.year || item?.year ? ` (${detail?.year || item?.year})` : '';
            const titleHeading = node('h2', '', '');
            titleHeading.id = 'discovery-detail-title';
            titleHeading.append(icon(mediaType === 'movie' ? 'film' : 'clapperboard'), node('span', '', ` ${mainTitle}${year}`));
            head.append(eyebrow, titleHeading);
        } else {
            const titleHeading = node('h2', '', 'CATALOGUE RECORD / 媒体档案');
            titleHeading.id = 'discovery-detail-title';
            head.append(titleHeading);
        }
        renderIcons(head);
    }

    function renderResourceSubmitStatus(resultId, rowElement = null) {
        const row = rowElement || elements.dialogBody.querySelector(`[data-resource-result-id="${resultId}"]`);
        const status = row?.querySelector('.discovery-resource-item-status');
        if (!status) return;
        const submitState = resourceSubmitStatus(resultId);
        const label = resourceStatusLabel(submitState);
        const statusKey = submitState ? `${submitState.status}:${label}` : 'idle';
        if (status.dataset.renderedStatusKey === statusKey) return;
        status.dataset.renderedStatusKey = statusKey;
        status.className = 'discovery-resource-item-status';
        status.replaceChildren();
        if (!submitState) {
            status.title = '';
            status.append(icon('sparkles'), node('span', '', '等待提交'));
            renderIcons(status);
            return;
        }
        status.title = label;
        status.classList.add(`is-${submitState.status || (submitState.ok ? 'success' : 'error')}`);
        if (submitState.status === 'submitting') status.append(icon('loader-circle'));
        else if (submitState.duplicate) status.append(icon('copy-check'));
        else if (submitState.status === 'partial') status.append(icon('circle-alert'));
        else status.append(icon(submitState.ok ? 'circle-check' : 'triangle-alert'));
        status.append(node('span', '', label));
        renderIcons(status);
    }

    function updateResourceBulkToolbar(message) {
        const toolbar = elements.dialogBody.querySelector('.discovery-resource-bulk');
        if (!toolbar) return;
        const downloadableIds = visibleResourceResults()
            .filter(isDownloadableResult)
            .map((result) => result.result_id)
            .filter((resultId) => !resourceResultTerminal(resultId))
            .slice(0, RESOURCE_SELECTION_LIMIT);
        const selectedCount = state.selectedResourceIds.size;
        const pendingCount = state.pendingResourceSelections.size;
        const readySelectedIds = [...state.selectedResourceIds].filter((resultId) => {
            return isDownloadableResult(state.resourceResults.get(resultId))
                && !resourceResultTerminal(resultId)
                && !resourceResultSubmitting(resultId);
        });
        const allSelected = downloadableIds.length > 0
            && downloadableIds.every((resultId) => state.selectedResourceIds.has(resultId));
        const selectAll = toolbar.querySelector('[data-resource-select-all]');
        const summary = toolbar.querySelector('[data-resource-batch-summary]');
        if (selectAll) {
            selectAll.disabled = (!downloadableIds.length && !pendingCount) || state.resourceBatchBusy;
            const labelText = pendingCount ? '清除待核对' : allSelected ? '清除选择' : '全选当前页';
            const iconName = pendingCount || allSelected ? 'square-x' : 'check-square';
            selectAll.replaceChildren(icon(iconName), node('span', '', labelText));
            selectAll.setAttribute('aria-label', labelText);
            selectAll.title = labelText;
            renderIcons(selectAll);
        }
        toolbar.querySelectorAll('[data-resource-batch-target]').forEach((button) => {
            const target = button.dataset.resourceBatchTarget || '';
            const eligibleIds = readySelectedIds.filter((resultId) => !resourceTargetSubmitted(resultId, target));
            button.disabled = eligibleIds.length === 0 || Boolean(pendingCount) || state.resourceBatchBusy;
            button.setAttribute('aria-busy', String(state.resourceBatchBusy));
        });
        if (message !== undefined) state.resourceBatchSummary = message;
        if (summary) {
            const summaryText = state.resourceBatchSummary || `已选 ${selectedCount} 条`;
            const exhausted = pendingCount && state.resourceSearchProgress?.phase === 'complete'
                && !resourceNextPage().siteIds.length
                && state.resourceSiteStatuses.every((site) => ['success', 'empty', 'disabled'].includes(site.status));
            const pendingText = pendingCount ? `，${exhausted ? '本轮未找到' : '待重新核对'} ${pendingCount} 条` : '';
            summary.textContent = `${summaryText}${pendingText}，最多选择 ${RESOURCE_SELECTION_LIMIT} 项`;
            summary.title = summary.textContent;
        }
    }

    function syncResourceControls(message) {
        for (const resultId of state.selectedResourceIds) {
            if (resourceResultTerminal(resultId)) state.selectedResourceIds.delete(resultId);
        }
        elements.dialogBody.querySelectorAll('[data-resource-result-id]').forEach((row) => {
            const resultId = row.dataset.resourceResultId || '';
            const result = state.resourceResults.get(resultId);
            const rowBusy = resourceResultSubmitting(resultId);
            const rowTerminal = resourceResultTerminal(resultId);
            const checkbox = row.querySelector('.discovery-resource-select');
            if (checkbox) {
                checkbox.checked = state.selectedResourceIds.has(resultId);
                checkbox.disabled = !isDownloadableResult(result) || state.resourceBatchBusy || rowBusy || rowTerminal;
            }
            row.querySelectorAll('.discovery-resource-action').forEach((button) => {
                const target = button.dataset.resourceSubmitTarget || '';
                button.disabled = !isDownloadableResult(result) || state.resourceBatchBusy || rowBusy
                    || resourceTargetSubmitted(resultId, target) || rowTerminal;
            });
            row.classList.toggle('is-selected', state.selectedResourceIds.has(resultId));
            row.classList.toggle('is-submitting', Boolean(rowBusy));
            renderResourceSubmitStatus(resultId, row);
        });
        updateResourceBulkToolbar(message);
    }

    function resourceBulkToolbar() {
        const toolbar = node('div', 'discovery-resource-bulk');
        const selectionActions = node('div', 'discovery-resource-selection-actions');
        const selectAll = node('button', 'jump-btn discovery-resource-selection-action discovery-resource-select-all-btn');
        selectAll.type = 'button';
        selectAll.setAttribute('data-resource-select-all', '');
        selectAll.append(icon('check-square'), node('span', '', '全选当前页'));
        selectAll.addEventListener('click', () => {
            state.resourceBatchSummary = '';
            if (state.pendingResourceSelections.size) {
                state.pendingResourceSelections.clear();
                syncResourceControls();
                return;
            }
            const downloadableIds = visibleResourceResults()
                .filter(isDownloadableResult)
                .map((result) => result.result_id)
                .filter((resultId) => !resourceResultTerminal(resultId));
            const allSelected = downloadableIds.length > 0 && downloadableIds.every((id) => state.selectedResourceIds.has(id));
            if (allSelected) {
                downloadableIds.forEach((id) => state.selectedResourceIds.delete(id));
            } else {
                const missingIds = downloadableIds.filter((resultId) => !state.selectedResourceIds.has(resultId));
                const availableSlots = Math.max(0, RESOURCE_SELECTION_LIMIT - state.selectedResourceIds.size);
                missingIds.slice(0, availableSlots).forEach((resultId) => state.selectedResourceIds.add(resultId));
                if (missingIds.length > availableSlots) {
                    const message = resourceSelectionLimitMessage();
                    renderResourceNotice({type: 'warning', message});
                    announce(message);
                }
            }
            syncResourceControls();
        });

        const summary = node('span', 'discovery-resource-batch-summary', '已选 0 条，最多选择 50 项');
        summary.setAttribute('data-resource-batch-summary', '');
        summary.setAttribute('aria-live', 'polite');

        selectionActions.append(selectAll, summary);

        const batchActions = node('div', 'discovery-resource-batch-actions');
        [
            ['qb', '推送 qB', 'cloud'],
            ['guangya', '推送 光鸭', 'send'],
            ['both', '同时推送两者', 'zap'],
        ].forEach(([target, label, iconName]) => {
            const button = node('button', `jump-btn discovery-resource-batch-action discovery-resource-batch-${target}`);
            button.type = 'button';
            button.setAttribute('data-resource-batch-target', target);
            button.disabled = state.selectedResourceIds.size === 0 || state.resourceBatchBusy;
            button.append(icon(iconName), node('span', '', label));
            button.addEventListener('click', (event) => submitResourceBatch(target, event.currentTarget));
            batchActions.append(button);
        });
        toolbar.append(selectionActions, batchActions);
        return toolbar;
    }

    function configureResourceSiteTrack(region) {
        region.tabIndex = 0;
        region.setAttribute('role', 'region');
        region.setAttribute('aria-label', '站点检索状态，可使用左右方向键横向查看');
        region.addEventListener('keydown', (event) => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const direction = event.key === 'ArrowLeft' ? -1 : 1;
            region.scrollBy({left: direction * 180, behavior: 'auto'});
        });
        return region;
    }

    function resourceSiteStatusFrame(region, hintText = '聚焦错误站点查看完整错误详情') {
        const frame = node('div', 'discovery-resource-sites-frame');
        frame.dataset.discoveryResourceSites = 'true';
        const details = node('div', 'discovery-resource-site-details');
        const hint = node('span', 'discovery-resource-site-details-hint', hintText);
        hint.hidden = true;
        details.append(hint);
        frame.append(region, details);
        return {frame, details, hint};
    }

    function resourceSiteDiagnostic(site) {
        const details = [];
        const query = String(site?.query || '').trim();
        const attempts = Math.max(0, Number.parseInt(site?.attempts || 0, 10) || 0);
        if (query) details.push(`查询“${query}”`);
        if (attempts) details.push(`尝试 ${attempts} 次`);
        return details.length ? `，${details.join('，')}` : '';
    }

    function resourceSiteName(siteId, providerName = '') {
        return String(providerName || RESOURCE_SITE_NAMES[siteId] || siteId || '未知站点');
    }

    function resourceSiteResultCount(siteId) {
        return [...state.resourceResults.values()].filter((result) => resourceSiteKey(result) === siteId).length;
    }

    function mergeResourceSiteStatuses(statuses, keepExisting, recoveringPage = false) {
        const all = keepExisting ? [...state.resourceSiteStatuses, ...statuses] : statuses;
        const pages = new Map(all.map((site) => [JSON.stringify([site.site_id, site.requested_page]), site]));
        if (recoveringPage) {
            const frontiers = resourceSiteFrontiers(pages.values());
            statuses.forEach((site) => {
                const last = frontiers.get(site.site_id);
                if (last && site.has_more === true && last.has_more === false
                    && last.requested_page > site.requested_page) {
                    // 较早的页恢复后，旧末页可能已接出新资源。先刷新原末页，再继续翻页。
                    pages.set(JSON.stringify([last.site_id, last.requested_page]), {...last, recheck: true});
                }
            });
        }
        return [...pages.values()];
    }

    function resourceSiteFrontiers(statuses = state.resourceSiteStatuses) {
        const frontiers = new Map();
        for (const site of statuses) {
            const current = frontiers.get(site.site_id);
            if (!current || site.requested_page >= current.requested_page) frontiers.set(site.site_id, site);
        }
        return frontiers;
    }

    function resourceNextPage() {
        const sites = [...resourceSiteFrontiers().values()]
            .filter((site) => (site.recheck || site.has_more === true) && site.pagination_supported !== false)
            .map((site) => ({id: site.site_id, page: site.requested_page + (site.recheck ? 0 : 1), recheck: site.recheck}));
        const page = Math.min(...sites.map((site) => site.page));
        const next = sites.filter((site) => site.page === page);
        const recheck = next.find((site) => site.recheck);
        if (recheck) return {page, siteId: recheck.id, siteIds: [recheck.id]};
        return {page, siteIds: next.map((site) => site.id)};
    }

    function resourceSearchSiteStatuses(statuses, diagnostics, requestedPage) {
        const normalized = asArray(statuses).map((site) => ({
            requested_page: requestedPage, ...site, diagnostics: asArray(site.diagnostics),
        }));
        asArray(diagnostics).forEach((diagnostic) => {
            const diagnosticName = String(diagnostic?.site_name || diagnostic?.site_id || '').trim().toLocaleLowerCase();
            if (!diagnosticName) return;
            const site = normalized.find((candidate) => [candidate.site_id, candidate.site_name]
                .some((name) => String(name || '').trim().toLocaleLowerCase() === diagnosticName));
            if (site && !site.diagnostics.includes(diagnostic)) {
                site.diagnostics.push(diagnostic);
                return;
            }
            if (site) return;
            normalized.push({
                requested_page: requestedPage,
                ...diagnostic,
                site_id: diagnostic.site_id || diagnostic.site_name,
                site_name: diagnostic.site_name || diagnostic.site_id,
                status: diagnostic.status || 'error',
                diagnostics: [diagnostic],
            });
        });
        return normalized;
    }

    function resourceDiagnosticMessage(diagnostic, fallbackName) {
        const labels = {success: '检索成功', partial: '部分完成', searching: '搜索中', empty: '暂无结果', error: '检索失败'};
        const name = resourceSiteName(diagnostic?.site_id, diagnostic?.site_name || fallbackName);
        const status = labels[diagnostic?.status] || diagnostic?.status || '诊断信息';
        let message = `${name}：${diagnostic?.message || status}`;
        if (diagnostic?.code) message += `（${diagnostic.code}）`;
        if (diagnostic?.count !== undefined && diagnostic?.count !== null) message += `，${diagnostic.count} 条`;
        if (diagnostic?.cached) message += '，来自缓存';
        return message;
    }

    function updateResourceSearchProgress(payload, eventType, resultCount, currentSiteIds, requestedPage) {
        const requestedSites = currentSiteIds ? new Set(currentSiteIds) : null;
        const statuses = asArray(payload?.site_statuses).filter((site) => {
            if (site.status === 'disabled') return false;
            if (!requestedSites) return true;
            return requestedSites.has(String(site.site_id || site.id || ''));
        });
        const failures = statuses.filter((site) => site.status === 'error').length;
        const partial = statuses.some((site) => site.status === 'partial');
        const waiting = statuses.some((site) => ['searching', 'pending'].includes(site.status));
        const isComplete = eventType === 'complete' && payload?.complete === true;
        const count = Math.max(0, Number(resultCount) || 0);
        if (!isComplete) {
            state.resourceSearchProgress = {
                phase: 'searching',
                status: 'pending',
                text: partial
                    ? (count ? `已找到 ${count} 条，部分站点仍在搜索` : '部分站点已返回，仍在搜索')
                    : `${count ? `本轮已找到 ${count} 条，` : ''}正在搜索站点`,
            };
            return;
        }
        if (state.resourceSiteStatuses.some((site) => ['error', 'partial'].includes(site.status)
            && (site.requested_page !== requestedPage || (requestedSites && !requestedSites.has(site.site_id))))) {
            state.resourceSearchProgress = {phase: 'partial', status: 'pending', text: '搜索结束 · 仍有页面未完整核验'};
        } else if (count) {
            state.resourceSearchProgress = {
                phase: 'complete',
                status: 'success',
                text: `搜索完成 · 本轮 ${count} 条结果${failures || partial ? '（部分站点未成功）' : ''}${payload?.truncated ? ' · 部分来源达到候选上限，可细化条件' : ''}`,
            };
        } else if (failures === statuses.length && failures > 0 && !waiting) {
            state.resourceSearchProgress = {phase: 'error', status: 'error', text: '综合搜索失败 · 所有站点均未成功'};
        } else if (failures || partial || waiting) {
            state.resourceSearchProgress = {phase: 'partial', status: 'pending', text: '搜索结束 · 部分站点未成功或未完成'};
        } else {
            state.resourceSearchProgress = {phase: 'complete', status: 'empty', text: '搜索完成 · 本轮暂无匹配结果'};
        }
    }

    function resourceSearchEmptyMessage() {
        const progress = state.resourceSearchProgress;
        if (progress?.phase === 'searching') return progress.text;
        if (progress?.phase === 'error') return '综合搜索失败，请查看站点诊断后重试。';
        if (progress?.phase === 'partial') return '没有可展示的资源，请查看未成功站点的诊断信息。';
        if (progress?.phase === 'incomplete') return '搜索中断，本次搜索未完成；请查看已返回的站点状态。';
        return '暂未找到匹配资源，可稍后重试。';
    }

    async function consumeIndexerSearchResponse(response, signal, onSnapshot) {
        const contentType = response.headers?.get?.('content-type')?.toLowerCase() || '';
        const jsonNegotiated = contentType.includes('application/json');
        if (!response.ok) {
            if (jsonNegotiated) return responseJSON(response);
            throw new Error(`索引搜索请求失败 (${response.status || 'HTTP'})`);
        }
        if (jsonNegotiated) {
            const payload = await responseJSON(response);
            await onSnapshot({...payload, complete: true}, 'complete');
            return true;
        }
        if (!contentType.includes('text/event-stream')) {
            throw new Error(`无法读取索引响应类型：${contentType || '未声明 Content-Type'}`);
        }
        if (!response.body?.getReader) throw new Error('当前浏览器无法读取索引搜索流');

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let lineParts = [];
        let lineLength = 0;
        let skipNextLF = false;
        let eventName = '';
        let dataLines = [];
        let eventChars = 0;
        let completed = false;
        const appendLine = (part) => {
            if (!part) return;
            lineLength += part.length;
            if (lineLength > MAX_INDEXER_EVENT_CHARS) throw new Error('索引搜索事件超过允许大小');
            lineParts.push(part);
            if (lineParts.length > 64) lineParts = [lineParts.join('')];
        };
        const takeLine = () => {
            const line = lineParts.length === 1 ? lineParts[0] : lineParts.join('');
            lineParts = [];
            lineLength = 0;
            return line;
        };
        const dispatch = async () => {
            const name = eventName;
            const data = dataLines.join('\n');
            eventName = '';
            dataLines = [];
            eventChars = 0;
            if (!data || !['progress', 'complete', 'error'].includes(name)) return;
            const payload = JSON.parse(data);
            if (name === 'error') {
                const error = new Error(payload?.error || '索引搜索终止失败');
                error.code = payload?.code || '';
                error.payload = payload;
                error.isIndexerSearchError = true;
                throw error;
            }
            if (name === 'complete' && payload?.complete !== true) {
                throw new Error('索引搜索完成事件缺少 complete 标记');
            }
            await onSnapshot(payload, name);
            if (name === 'complete') completed = true;
        };
        const handleLine = async (line) => {
            if (!line) {
                await dispatch();
                return;
            }
            eventChars += line.length + 1;
            if (eventChars > MAX_INDEXER_EVENT_CHARS) throw new Error('索引搜索事件超过允许大小');
            if (line.startsWith(':')) return;
            const separator = line.indexOf(':');
            const field = separator < 0 ? line : line.slice(0, separator);
            let value = separator < 0 ? '' : line.slice(separator + 1);
            if (value.startsWith(' ')) value = value.slice(1);
            if (field === 'event') eventName = value;
            else if (field === 'data') dataLines.push(value);
        };
        const consumeText = async (text) => {
            let offset = 0;
            if (skipNextLF) {
                skipNextLF = false;
                if (text.startsWith('\n')) offset = 1;
            }
            while (offset < text.length) {
                const cr = text.indexOf('\r', offset);
                const lf = text.indexOf('\n', offset);
                const boundary = cr < 0 ? lf : lf < 0 ? cr : Math.min(cr, lf);
                if (boundary < 0) {
                    appendLine(text.slice(offset));
                    break;
                }
                appendLine(text.slice(offset, boundary));
                await handleLine(takeLine());
                if (completed) return;
                const isCR = text[boundary] === '\r';
                offset = boundary + 1;
                if (isCR) {
                    if (text[offset] === '\n') offset += 1;
                    else if (offset === text.length) skipNextLF = true;
                }
            }
        };
        try {
            while (true) {
                if (signal?.aborted) {
                    const abortError = new Error('请求已取消');
                    abortError.name = 'AbortError';
                    throw abortError;
                }
                const {done, value} = await reader.read();
                if (done) break;
                await consumeText(decoder.decode(value, {stream: true}));
                if (completed) break;
            }
            await consumeText(decoder.decode());
            if (lineLength) await handleLine(takeLine());
            if (dataLines.length) await dispatch();
        } finally {
            try {
                await reader.cancel();
            } catch (_) {
                // 读取结束、取消或协议错误时都释放底层流。
            }
            reader.releaseLock();
        }
        if (!completed) throw new Error('搜索连接中断，本次搜索未收到完成事件');
        return true;
    }

    function retryResourceSite(siteId, page) {
        const context = state.resourceSearchContext;
        if (!context || !siteId) return Promise.resolve();
        return loadResources(context.item, context.detail, context.detailRequestId, {siteId, page});
    }

    function updateResourceSiteStatuses(panel) {
        const previous = panel.querySelector('[data-discovery-resource-sites]');
        if (!previous) return;
        const focused = previous.contains(document.activeElement) ? document.activeElement : null;
        const filter = focused?.getAttribute('data-resource-site-filter');
        const retry = focused?.getAttribute('data-resource-site-retry');
        const retryPage = focused?.getAttribute('data-resource-retry-page');
        const replacement = resourceSiteStatuses(state.resourceSiteStatuses);
        previous.replaceWith(replacement);
        if (filter != null || retry != null) {
            const attribute = retry != null ? 'data-resource-site-retry' : 'data-resource-site-filter';
            const value = retry ?? filter;
            const target = [...replacement.querySelectorAll(`[${attribute}]`)]
                .find((button) => button.getAttribute(attribute) === value
                    && (retry == null || button.getAttribute('data-resource-retry-page') === retryPage))
                || [...replacement.querySelectorAll('[data-resource-site-filter]')]
                    .find((button) => button.getAttribute('data-resource-site-filter') === value);
            target?.focus({preventScroll: true});
        }
    }

    function resourceSiteStatuses(statuses) {
        const siteStatuses = asArray(statuses);
        const region = configureResourceSiteTrack(node('div', 'discovery-resource-sites'));
        const {frame, details, hint} = resourceSiteStatusFrame(region, '选择源站筛选资源；失败站点可单独重试');
        const detailMessages = new Map();
        const syncVisibleMessage = () => {
            const focusedDetail = [...detailMessages].find(([, message]) => message.contains(document.activeElement));
            const activeChip = focusedDetail?.[0] || region.querySelector('.discovery-resource-site-status.has-detail:focus')
                || region.querySelector('.discovery-resource-site-status.has-detail.is-hovered')
                || region.querySelector('.discovery-resource-site-status.has-detail[aria-pressed="true"]');
            let hasVisible = false;
            detailMessages.forEach((message, chip) => {
                const visible = chip === activeChip;
                message.classList.toggle('is-visible', visible);
                if (visible) hasVisible = true;
            });
            details.classList.toggle('is-visible', hasVisible);
            hint.hidden = true;
        };
        details.addEventListener('focusin', syncVisibleMessage);
        details.addEventListener('focusout', () => window.requestAnimationFrame(syncVisibleMessage));
        const createFilterButton = (siteId, label, accessibleLabel, status = 'success') => {
            const button = node('button', `discovery-resource-site-status is-${status} is-filter`);
            button.type = 'button';
            button.setAttribute('data-resource-site-filter', siteId);
            button.setAttribute('aria-label', accessibleLabel);
            button.setAttribute('aria-pressed', String(siteId === state.activeResourceSiteId));
            button.classList.toggle('is-active', siteId === state.activeResourceSiteId);
            button.append(node('span', '', label));
            button.addEventListener('click', () => {
                setActiveResourceSite(siteId);
                syncVisibleMessage();
            });
            return button;
        };
        const attachDetailEvents = (chip) => {
            chip.addEventListener('focus', syncVisibleMessage);
            chip.addEventListener('blur', () => window.requestAnimationFrame(syncVisibleMessage));
            chip.addEventListener('mouseenter', () => {
                chip.classList.add('is-hovered');
                syncVisibleMessage();
            });
            chip.addEventListener('mouseleave', () => {
                chip.classList.remove('is-hovered');
                syncVisibleMessage();
            });
        };
        const attachDetails = (chip, entries) => {
            if (!entries.length) return;
            chip.classList.add('has-detail');
            const status = entries.some(({site, status: siteStatus}) => siteStatus === 'error'
                || siteStatus === 'partial' || asArray(site.diagnostics).some((diagnostic) => diagnostic.status === 'error')) ? 'error'
                : 'empty';
            const message = node('div', `discovery-resource-site-message is-${status}`);
            const descriptions = entries.flatMap(({site, siteId, status}) => {
                const lines = [];
                if (site.message || ['error', 'empty'].includes(status)) {
                    lines.push(
                        `${resourceSiteName(siteId, site.site_name)}${entries.length > 1 ? ` 第 ${site.requested_page} 页` : ''}：${site.message || (status === 'empty' ? '本次检索没有匹配资源' : '站点检索失败')}${resourceSiteDiagnostic(site)}`,
                    );
                }
                lines.push(...asArray(site.diagnostics).map((diagnostic) => {
                    return resourceDiagnosticMessage(diagnostic, resourceSiteName(siteId, site.site_name));
                }));
                return lines;
            });
            message.append(node('span', '', descriptions.join('；')));
            entries.forEach(({site, siteId, status}) => {
                const canRetry = status === 'error' ? site.retryable !== false : status === 'partial' && site.retryable === true;
                if (!siteId || !canRetry) return;
                const retry = node('button', 'jump-btn discovery-resource-site-retry', `重试 ${resourceSiteName(siteId, site.site_name)}`);
                retry.type = 'button';
                retry.setAttribute('data-resource-site-retry', siteId);
                retry.setAttribute('data-resource-retry-page', String(site.requested_page));
                retry.setAttribute('aria-label', `重新检索 ${resourceSiteName(siteId, site.site_name)} 第 ${site.requested_page} 页`);
                if (entries.length > 1) retry.append(` 第 ${site.requested_page} 页`);
                retry.addEventListener('click', (event) => {
                    event.stopPropagation();
                    if (state.resourceSearchController) return;
                    retry.disabled = true;
                    retry.setAttribute('aria-busy', 'true');
                    retryResourceSite(siteId, site.requested_page).catch(() => {});
                });
                message.append(retry);
            });
            detailMessages.set(chip, message);
            details.append(message);
            attachDetailEvents(chip);
        };
        const labels = {
            success: '检索成功', partial: '部分完成', searching: '搜索中', pending: '等待中',
            empty: '暂无结果', error: '检索失败', disabled: '未启用',
        };
        const normalizedStatus = (site) => Object.prototype.hasOwnProperty.call(labels, site.status) ? site.status : 'error';
        const displayStatus = (status, count) => {
            if (status === 'searching' || status === 'pending') return 'pending';
            if (status === 'partial') return count ? 'success' : 'pending';
            return status;
        };
        if (state.resourceSearchProgress) {
            const progress = node(
                'span',
                `discovery-resource-site-status is-${state.resourceSearchProgress.status}`,
                '检索',
            );
            progress.append(node('span', 'sr-only', state.resourceSearchProgress.text));
            progress.setAttribute('role', 'status');
            progress.setAttribute('aria-live', 'polite');
            progress.setAttribute('aria-label', state.resourceSearchProgress.text);
            progress.title = state.resourceSearchProgress.text;
            region.append(progress);
        }
        const allButton = createFilterButton('', `全部 ${state.resourceResults.size}`, `显示全部 ${state.resourceResults.size} 条资源`);
        region.append(allButton);

        resourceSiteFrontiers(siteStatuses).forEach((site) => {
            const pendingPages = siteStatuses.filter((entry) => entry.site_id === site.site_id && entry !== site
                && ['error', 'partial'].includes(entry.status));
            const currentStatus = normalizedStatus(site);
            const status = pendingPages.length && ['success', 'empty'].includes(currentStatus) ? 'partial' : currentStatus;
            const siteId = String(site.site_id || site.id || site.site_name || '');
            const siteName = resourceSiteName(siteId, site.site_name);
            const statusLabel = labels[status];
            const count = resourceSiteResultCount(siteId);
            const chipStatus = displayStatus(status, count);
            const accessibleLabel = `${siteName}：${statusLabel}`
                + (site.message ? `，${site.message}` : '')
                + resourceSiteDiagnostic(site)
                + (asArray(site.diagnostics).length ? `，${site.diagnostics.length} 条诊断信息` : '');

            let chip;
            if (status !== 'disabled' && siteId) {
                const suffix = status === 'error' ? '失败'
                    : status === 'empty' ? '0'
                        : status === 'partial' ? '部分'
                            : ['searching', 'pending'].includes(status) ? labels[status] : String(count);
                chip = createFilterButton(
                    siteId,
                    `${siteName} ${suffix}`,
                    `${accessibleLabel}，点击筛选该站点资源`,
                    chipStatus,
                );
            } else {
                chip = node(
                    'span',
                    `discovery-resource-site-status is-${chipStatus}`,
                    siteName,
                );
                chip.setAttribute('aria-label', accessibleLabel);
            }
            chip.title = accessibleLabel;
            if (['error', 'empty', 'partial'].includes(status) || site.message
                || asArray(site.diagnostics).length) {
                const entries = pendingPages.map((entry) => ({site: entry, siteId, status: normalizedStatus(entry)}));
                if (['error', 'empty', 'partial'].includes(currentStatus) || site.message || asArray(site.diagnostics).length) {
                    entries.push({site, siteId, status: currentStatus});
                }
                attachDetails(chip, entries);
            }
            if (site.message) chip.append(node('span', 'sr-only', site.message));
            region.append(chip);
        });

        syncResourceSiteFilterControls();
        syncVisibleMessage();
        return frame;
    }


    function resourceSubmissionState(item, responseReceived = true, previous = null) {
        const submittedTargets = new Set([
            ...asArray(previous?.submitted_targets),
            ...asArray(previous?.succeeded),
            ...asArray(item?.succeeded),
        ]);
        const base = {...item, submitted_targets: [...submittedTargets]};
        if (['result_expired', 'result_not_found'].includes(item.code)
            || ['资源结果已过期', '资源结果不存在'].includes(item.error)) {
            return {...base, status: 'expired'};
        }
        if (item.duplicate) return {...base, status: 'duplicate'};
        if (item.status === 'manual_review') return {...base, status: 'manual_review'};
        const hasFailedTargets = asArray(item.failed).length > 0;
        if (item.status === 'partial' || (item.ok === true && hasFailedTargets)) {
            return {...base, status: 'partial'};
        }
        if (item.ok) return {...base, status: 'success'};
        return {...base, status: responseReceived ? 'error' : 'request_unknown'};
    }

    function resourceResultKey(resultId) {
        return state.resourceResults.get(resultId)?.resource_key || resultId;
    }

    function resourceSubmitStatus(resultId) {
        const submitState = state.resourceSubmitState.get(resourceResultKey(resultId));
        if (submitState?.status !== 'expired') return submitState;
        const currentReference = state.resourceResults.get(resultId)?.downloadResultId || resultId;
        if (submitState.downloadResultId === currentReference) return submitState;
        // 只有原短期引用过期，已确认的下载目标仍有效。
        return submitState.submitted_targets.length ? {...submitState, status: 'success', ok: true} : undefined;
    }

    function resourceSubmittedTargets(resultId) {
        const submitState = resourceSubmitStatus(resultId);
        return new Set([
            ...asArray(submitState?.submitted_targets),
            ...asArray(submitState?.succeeded),
        ]);
    }

    function resourceTargetSubmitted(resultId, target) {
        const submitted = resourceSubmittedTargets(resultId);
        if (target === 'both') return submitted.has('qb') && submitted.has('guangya');
        return submitted.has(target);
    }

    function isCompleteResourceSuccess(item) {
        return Boolean(item?.ok)
            && !item.duplicate
            && item.status !== 'partial'
            && asArray(item.failed).length === 0;
    }

    function isTerminalResourceSelection(item) {
        if (RESOURCE_TERMINAL_STATUSES.has(item?.status)) return true;
        const submitted = new Set([
            ...asArray(item?.submitted_targets),
            ...asArray(item?.succeeded),
        ]);
        return submitted.has('qb') && submitted.has('guangya');
    }

    function resourceResultTerminal(resultId) {
        return isTerminalResourceSelection(resourceSubmitStatus(resultId));
    }

    function normalizeResourceBatchItems(resultKeys, items, responseReceived = true, rowIds = null) {
        const returned = new Map();
        asArray(items).forEach((item) => {
            const responseId = String(item?.result_id || '');
            const resultId = rowIds ? rowIds.get(responseId) : responseId;
            if (!resultKeys.has(resultId) || returned.has(resultId)) return;
            returned.set(resultId, resourceSubmissionState(
                {...item, result_id: resultId, downloadResultId: responseId},
                responseReceived, state.resourceSubmitState.get(resultKeys.get(resultId)),
            ));
        });
        return [...resultKeys].map(([resultId, key]) => {
            return returned.get(resultId) || resourceSubmissionState({
                result_id: resultId,
                ok: false,
                duplicate: false,
                failed: [],
                error: '服务端未返回该资源的提交结果',
            }, false, state.resourceSubmitState.get(key));
        });
    }

    function summarizeResourceBatchItems(items) {
        const summary = {
            total: items.length,
            succeeded: 0,
            partial: 0,
            review_required: 0,
            failed: 0,
            duplicate: 0,
        };
        items.forEach((item) => {
            if (item.duplicate) {
                summary.duplicate += 1;
            } else if (isCompleteResourceSuccess(item)) {
                summary.succeeded += 1;
            } else if (item.status === 'partial') {
                summary.partial += 1;
            } else if (item.status === 'manual_review') {
                summary.review_required += 1;
            } else {
                summary.failed += 1;
            }
        });
        return summary;
    }

    async function submitResourceBatch(target, trigger = null) {
        if (state.resourceBatchBusy || state.pendingResourceSelections.size) return;
        const detailRequestId = state.detailRequestId;
        const selectedResultIds = [...state.selectedResourceIds].filter((resultId) => {
            return isDownloadableResult(state.resourceResults.get(resultId))
                && !resourceTargetSubmitted(resultId, target);
        });
        const busyResultIds = selectedResultIds.filter((resultId) => {
            return resourceResultSubmitting(resultId);
        });
        const resultIds = selectedResultIds.filter((resultId) => {
            return !resourceResultSubmitting(resultId);
        }).slice(0, RESOURCE_SELECTION_LIMIT);
        if (busyResultIds.length) {
            const message = `已跳过 ${busyResultIds.length} 个正在提交的资源`;
            renderResourceNotice({type: 'warning', message});
            announce(message);
        }
        if (!resultIds.length) {
            syncResourceControls();
            return;
        }
        const selection = resultIds.map((id) => state.resourceResults.get(id));
        const rowIds = new Map(selection.map((item) => [item.downloadResultId || item.result_id, item.result_id]));
        const targetLabel = target === 'qb' ? 'qBittorrent' : target === 'guangya' ? '光鸭' : 'qBittorrent 与光鸭';
        const message = [`目标：${targetLabel}`, ...selection.map((item) =>
            `${resourceSiteName(resourceSiteKey(item), item.site_name)} · ${item.title || '未命名资源'}`,
        )].join('\n');
        const confirmation = window.appConfirm?.({
            trigger,
            kicker: '资源下载',
            title: `提交 ${resultIds.length} 条资源？`,
            message,
            confirmText: `提交到${target === 'both' ? '两者' : target === 'qb' ? ' qB' : '光鸭'}`,
            icon: 'send',
        });
        const confirmationMessage = document.getElementById('appConfirmMessage');
        if (confirmationMessage) {
            confirmationMessage.style.maxHeight = 'min(45vh, 320px)';
            confirmationMessage.style.overflowY = 'auto';
            confirmationMessage.tabIndex = 0;
        }
        let confirmed;
        try {
            confirmed = await confirmation;
        } finally {
            if (confirmationMessage) {
                confirmationMessage.style.removeProperty('max-height');
                confirmationMessage.style.removeProperty('overflow-y');
                confirmationMessage.removeAttribute('tabindex');
            }
        }
        if (!confirmed || state.detailRequestId !== detailRequestId || state.resourceBatchBusy
            || state.pendingResourceSelections.size || !selection.every((item) => {
                const id = item.result_id;
                const current = state.resourceResults.get(id);
                return state.selectedResourceIds.has(id) && !resourceResultSubmitting(id)
                    && !resourceTargetSubmitted(id, target) && isDownloadableResult(current)
                    && (current.downloadResultId || id) === (item.downloadResultId || id);
            })) return;
        const resultKeys = new Map(resultIds.map((id) => [id, resourceResultKey(id)]));
        const submission = beginResourceSubmission(detailRequestId, resultKeys.values());
        state.resourceBatchBusy = true;
        resultKeys.forEach((key, resultId) => {
            state.resourceSubmitState.set(key, {
                result_id: resultId,
                status: 'submitting',
                submitted_targets: [...resourceSubmittedTargets(resultId)],
                message: `正在批量提交到 ${target === 'qb' ? 'qB' : target === 'guangya' ? '光鸭' : 'qB + 光鸭'}…`,
            });
        });
        syncResourceControls(`正在提交 0 / ${resultIds.length}`);
        try {
            const payload = await api(INDEXER_DOWNLOAD_BATCH_PATH, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({result_ids: [...rowIds.keys()], target}),
            });
            const items = normalizeResourceBatchItems(resultKeys, payload.items, true, rowIds);
            const summary = summarizeResourceBatchItems(items);
            const countsMessage = `成功 ${summary.succeeded}，部分 ${summary.partial}，待核对 ${summary.review_required}，失败 ${summary.failed}，重复 ${summary.duplicate}`;
            const requiresManualReview = summary.partial > 0
                || summary.review_required > 0
                || summary.failed > 0;
            const message = requiresManualReview
                ? `${countsMessage}；${RESOURCE_MANUAL_REVIEW_MESSAGE}`
                : countsMessage;
            const alertType = summary.partial > 0 || summary.review_required > 0 ? 'warning'
                : summary.failed > 0 ? (summary.succeeded ? 'warning' : 'error')
                    : summary.duplicate > 0 ? 'warning' : 'success';
            if (resourceSubmissionContextActive(submission)) {
                items.forEach((item) => state.resourceSubmitState.set(resultKeys.get(item.result_id), item));
                state.resourceBatchBusy = false;
                syncResourceControls(message);
            }
            notifyResourceCompletion({
                type: alertType,
                title: summary.partial > 0 ? '批量提交部分完成'
                    : summary.review_required > 0 ? '批量提交需要核对' : '批量提交完成',
                message,
            }, submission);
        } catch (error) {
            const items = normalizeResourceBatchItems(resultKeys, resultIds.map((resultId) => {
                return {
                    result_id: resultId,
                    ok: false,
                    duplicate: false,
                    failed: [],
                    error: error.message || '批量提交请求失败',
                };
            }), false);
            const message = `提交状态未知，共 ${resultIds.length} 项；先核对下载列表，不要直接重复提交`;
            if (resourceSubmissionContextActive(submission)) {
                items.forEach((item) => state.resourceSubmitState.set(resultKeys.get(item.result_id), item));
                state.resourceBatchBusy = false;
                syncResourceControls(message);
            }
            notifyResourceCompletion({type: 'error', title: '批量提交失败', message}, submission);
        } finally {
            state.resourceSubmissionRequests.delete(submission.requestId);
            if (resourceSubmissionContextActive(submission) && state.resourceBatchBusy) {
                state.resourceBatchBusy = false;
            }
            if (dialogIsOpen()) syncResourceControls();
        }
    }

    function resourceActionButton(result, label, target, iconName) {
        const resultId = String(result?.result_id || '');
        const button = node('button', 'jump-btn discovery-resource-action');
        button.type = 'button';
        button.dataset.resourceSubmitTarget = target;
        button.append(icon(iconName), node('span', '', label));
        const unavailable = !isDownloadableResult(result);
        button.disabled = unavailable;
        if (unavailable) button.title = '当前资源暂不可下载';
        button.addEventListener('click', async () => {
            const currentResult = state.resourceResults.get(resultId) || result;
            if (button.disabled || !resultId || !currentResult.result_id) return;
            const key = resourceResultKey(resultId);
            const downloadResultId = currentResult.downloadResultId || resultId;
            const submission = beginResourceSubmission(state.detailRequestId, [key]);
            state.resourceBatchSummary = '';
            button.disabled = true;
            button.classList.add('is-busy');
            button.setAttribute('aria-busy', 'true');
            state.resourceSubmitState.set(key, {
                result_id: resultId,
                status: 'submitting',
                submitted_targets: [...resourceSubmittedTargets(resultId)],
                message: `正在提交到${label}…`,
            });
            syncResourceControls();
            try {
                const payload = await api(INDEXER_DOWNLOAD_PATH, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({result_id: downloadResultId, target}),
                });
                const item = resourceSubmissionState(
                    {...payload, result_id: resultId, downloadResultId},
                    true,
                    state.resourceSubmitState.get(key),
                );
                const complete = isCompleteResourceSuccess(item);
                const message = complete ? `已发送到${label}。` : resourceStatusLabel(item);
                const notification = item.duplicate
                    ? resourceDuplicateNotification(key, item, target, label)
                    : {
                        type: complete ? 'success' : (item.status === 'partial' ? 'warning' : 'error'),
                        title: complete ? '已提交' : (item.status === 'partial' ? '部分完成' : '提交失败'),
                        message,
                };
                if (resourceSubmissionContextActive(submission)) {
                    state.resourceSubmitState.set(key, item);
                    button.disabled = false;
                    button.classList.remove('is-busy');
                    button.setAttribute('aria-busy', 'false');
                    syncResourceControls();
                }
                notifyResourceCompletion(notification, submission);
            } catch (error) {
                const payload = error.payload || {};
                const responseReceived = Boolean(
                    payload.status || payload.duplicate || payload.request_id
                    || payload.succeeded || payload.failed
                );
                const item = resourceSubmissionState({
                    ...payload,
                    result_id: resultId,
                    downloadResultId,
                    ok: Boolean(payload.ok),
                    error: payload.error || error.message || '资源下载提交失败。',
                }, responseReceived, state.resourceSubmitState.get(key));
                const message = resourceStatusLabel(item);
                if (resourceSubmissionContextActive(submission)) {
                    state.resourceSubmitState.set(key, item);
                    button.disabled = false;
                    button.classList.remove('is-busy');
                    button.setAttribute('aria-busy', 'false');
                    syncResourceControls();
                }
                const notification = item.duplicate
                    ? resourceDuplicateNotification(key, item, target, label)
                    : {
                        type: item.status === 'request_unknown' || item.status === 'expired' ? 'warning' : 'error',
                        title: item.status === 'expired' ? '资源已过期' : item.status === 'request_unknown' ? '状态未知' : '提交失败',
                        message,
                    };
                notifyResourceCompletion(notification, submission);
            } finally {
                state.resourceSubmissionRequests.delete(submission.requestId);
                if (dialogIsOpen()) syncResourceControls();
            }
        });
        return button;
    }


    function resourceMatchSummary(result) {
        const reasons = asArray(result.match_reasons)
            .map((reason) => RESOURCE_MATCH_REASON_LABELS[reason] || '')
            .filter(Boolean);
        return reasons.slice(0, 3).join(' · ');
    }

    function resourceRow(result) {
        const row = node('article', 'discovery-resource-row');
        row.dataset.resourceResultId = result.result_id || '';
        row.dataset.resourceSiteId = resourceSiteKey(result);
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'discovery-resource-select';
        checkbox.disabled = !isDownloadableResult(result);
        checkbox.setAttribute('aria-label', `选择资源 ${result.title || '未命名资源'}`);
        checkbox.addEventListener('change', () => {
            if (!result.result_id) return;
            state.resourceBatchSummary = '';
            if (checkbox.checked) state.pendingResourceSelections.delete(result.resource_key);
            setResourceSelected(result.result_id, checkbox.checked);
            syncResourceControls();
        });
        const copy = node('div', 'discovery-resource-copy');
        const badges = node('div', 'discovery-resource-badges');
        badges.append(
            node('span', 'discovery-resource-site', resourceSiteName(resourceSiteKey(result), result.site_name)),
        );
        const position = resourcePositionLabel(result);
        if (position) {
            badges.append(node('span', 'discovery-resource-category', position));
        }
        if (Number.isFinite(Number(result.relevance_score))) {
            badges.append(node('span', 'discovery-resource-score', `${Number(result.relevance_score)} MATCH`));
        }
        if (Number(result.cluster_size || 1) > 1) {
            badges.append(node('span', 'discovery-resource-cluster', `${Number(result.cluster_size)} 个相近来源`));
        }
        const titleRow = node('div', 'discovery-resource-title-row');
        titleRow.append(node('h4', '', result.title || '未命名资源'));
        copy.append(badges, titleRow);
        const matchSummary = resourceMatchSummary(result);
        if (matchSummary) copy.append(node('p', 'discovery-resource-match', matchSummary));
        const metrics = node('div', 'discovery-resource-metrics');
        const sizeText = resourceFormattedSize(result.size_bytes) || result.size_text || (result.size_bytes ? `${result.size_bytes} B` : '');
        [
            resourceMetric('', sizeText, 'folder', 'discovery-metric-size'),
            resourceMetric('', result.seeders, 'arrow-up', 'discovery-metric-seeders'),
            resourceMetric('', result.leechers, 'arrow-down', 'discovery-metric-leechers'),
            resourceMetric('', result.downloads, 'check', 'discovery-metric-downloads'),
            resourceMetric('', resourcePublishedLabel(result.published_at), 'clock-3', 'discovery-metric-published'),
        ].filter(Boolean).forEach((metric) => metrics.append(metric));
        if (metrics.childElementCount) copy.append(metrics);
        const itemStatus = node('div', 'discovery-resource-item-status');
        itemStatus.dataset.renderedStatusKey = 'idle';
        itemStatus.setAttribute('role', 'status');
        itemStatus.setAttribute('aria-live', 'polite');
        itemStatus.append(icon('sparkles'), node('span', '', '等待提交'));
        const actions = node('div', 'discovery-resource-actions');
        const actionHead = node('div', 'discovery-resource-action-head');
        actionHead.append(node('span', 'discovery-resource-action-label', '发送至'), itemStatus);
        const actionButtons = node('div', 'discovery-resource-action-buttons');
        if (result.source_url) {
            const sourceLink = node('a', 'discovery-resource-source-link');
            sourceLink.href = result.source_url;
            sourceLink.target = '_blank';
            sourceLink.rel = 'noopener noreferrer';
            sourceLink.title = '核验源站';
            sourceLink.setAttribute('aria-label', '核验源站');
            sourceLink.append(icon('link'));
            actionButtons.append(sourceLink);
        }
        actionButtons.append(
            resourceActionButton(result, 'qBittorrent', 'qb', 'download'),
            resourceActionButton(result, '光鸭', 'guangya', 'cloud-download'),
        );
        actions.append(actionHead, actionButtons);
        row.append(checkbox, copy, actions);
        return row;
    }

    function updateResourceRowContent(row, result) {
        row.dataset.resourceSiteId = resourceSiteKey(result);
        const checkbox = row.querySelector('.discovery-resource-select');
        if (checkbox) {
            checkbox.disabled = !isDownloadableResult(result);
            checkbox.setAttribute('aria-label', `选择资源 ${result.title || '未命名资源'}`);
        }
        const currentCopy = row.querySelector('.discovery-resource-copy');
        const nextRow = resourceRow(result);
        const nextCopy = nextRow.querySelector('.discovery-resource-copy');
        if (currentCopy && nextCopy) currentCopy.replaceChildren(...nextCopy.childNodes);

        const currentActions = row.querySelector('.discovery-resource-action-buttons');
        const nextActions = nextRow.querySelector('.discovery-resource-action-buttons');
        const currentSource = currentActions?.querySelector('.discovery-resource-source-link');
        const nextSource = nextActions?.querySelector('.discovery-resource-source-link');
        if (currentSource && nextSource) {
            currentSource.href = nextSource.href;
            currentSource.title = nextSource.title;
            currentSource.setAttribute('aria-label', nextSource.getAttribute('aria-label') || '核验源站');
        } else if (currentSource) {
            currentSource.remove();
        } else if (nextSource && currentActions) {
            currentActions.prepend(nextSource);
        }
        row.querySelectorAll('.discovery-resource-action').forEach((button) => {
            button.title = isDownloadableResult(result) ? '' : '当前资源暂不可下载';
        });
    }

    function resourceLoadingRows() {
        const fragment = document.createDocumentFragment();
        for (let index = 0; index < 4; index += 1) {
            const row = node('div', 'discovery-resource-row is-skeleton');
            row.setAttribute('aria-hidden', 'true');
            row.append(
                node('span', 'discovery-resource-skeleton-check'),
                node('span', 'discovery-resource-skeleton-copy'),
                node('span', 'discovery-resource-skeleton-actions'),
            );
            fragment.append(row);
        }
        return fragment;
    }

    function resourceInfoBanner() {
        const banner = node('div', 'discovery-resource-info-banner');
        banner.hidden = true;
        return banner;
    }

    function resourceMediaHeader(item, detail, mappingPayload = {}) {
        const banner = resourceInfoBanner();
        banner.classList.add('discovery-resource-media-header');
        banner.hidden = true;
        return banner;
    }

    function compactDetailContext(item, detail, mappingPayload = {}) {
        return resourceInfoBanner();
    }

    function activeResourceSiteName() {
        if (!state.activeResourceSiteId) return '全部';
        const site = state.resourceSiteStatuses.find((status) => {
            const siteId = String(status.site_id || status.id || status.site_name || '');
            return siteId === state.activeResourceSiteId;
        });
        return resourceSiteName(state.activeResourceSiteId, site?.site_name || site?.name);
    }

    function syncResourceHeadTitle() {
        const headTitle = elements.dialogBody?.querySelector('.discovery-resource-head h3');
        if (!headTitle) return;
        const siteName = activeResourceSiteName();
        const position = state.resourceSearchContext?.item.resourcePosition;
        headTitle.replaceChildren(position ? '索引结果 · ' + resourcePositionLabel(position) : '索引结果',
            node('span', 'discovery-resource-head-hint', `（${siteName}）`));
    }

    function resourcePanel(item, detail, mappingPayload = {}) {
        const panel = node('section', 'discovery-resource-panel');
        panel.dataset.discoveryResourcePanel = 'true';
        const mediaHeader = resourceMediaHeader(item, detail, mappingPayload);
        const siteTrack = configureResourceSiteTrack(node('div', 'discovery-resource-sites'));
        siteTrack.append(node('span', 'discovery-resource-site-status is-pending', '等待站点状态'));
        const {frame: sites} = resourceSiteStatusFrame(siteTrack, '选择源站筛选资源；失败站点可单独重试');
        const head = node('header', 'discovery-resource-head');
        const copy = node('div', 'discovery-resource-head-copy');
        const headTitle = node('h3', '', '索引结果');
        headTitle.append(node('span', 'discovery-resource-head-hint', '（全部）'));
        copy.append(headTitle);
        const tools = node('div', 'discovery-resource-head-tools');
        const sortLabel = node('label', 'discovery-resource-sort-label');
        sortLabel.append(node('span', '', '排序: '));
        const sort = document.createElement('select');
        sort.className = 'form-select discovery-resource-sort';
        sort.setAttribute('data-resource-sort', '');
        sort.setAttribute('aria-label', '资源排序');
        sort.title = '优先展示作品与年份匹配的结果；所选排序在同一匹配级别内生效。源站原始顺序除外。';
        RESOURCE_SORT_OPTIONS.forEach(([value, label]) => {
            const option = document.createElement('option');
            option.value = value;
            option.textContent = label;
            sort.append(option);
        });
        sort.value = state.resourceSort;
        sort.addEventListener('change', () => {
            void setResourceSort(sort.value);
        });
        sortLabel.append(sort);
        tools.append(sortLabel);
        head.append(copy, tools);
        const list = node('div', 'discovery-resource-list');
        list.dataset.discoveryResourceList = 'true';
        list.append(resourceLoadingRows());
        const notice = node('div', 'discovery-resource-notice', '等待资源操作');
        notice.setAttribute('data-resource-notice', '');
        notice.setAttribute('role', 'status');
        notice.setAttribute('aria-live', 'polite');
        notice.hidden = true;
        const pagination = node('div', 'discovery-resource-pagination');
        pagination.hidden = true;
        pagination.setAttribute('data-resource-pagination', '');
        const loadMore = node('button', 'jump-btn discovery-resource-load-more', '加载更多资源');
        loadMore.type = 'button';
        loadMore.addEventListener('click', async () => {
            const context = state.resourceSearchContext;
            if (state.resourceSearchController || !context) return;
            if (state.pendingResourceSort) {
                await loadResources(context.item, context.detail, context.detailRequestId, {sortMode: state.pendingResourceSort});
                return;
            }
            const next = resourceNextPage();
            if (next.siteIds.length) await loadResources(context.item, context.detail, context.detailRequestId, next);
        });
        pagination.append(loadMore);
        panel.append(mediaHeader, sites, head, list, pagination, resourceBulkToolbar(), notice);
        return panel;
    }

    function focusResourceWorkbench() {
        const panel = elements.dialogBody.querySelector('[data-discovery-resource-panel]');
        if (!panel) return;
        panel.tabIndex = -1;
        window.requestAnimationFrame(() => {
            const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
            panel.scrollIntoView({behavior: reducedMotion ? 'auto' : 'smooth', block: 'start'});
            panel.focus({preventScroll: true});
            announce('已定位到资源检索区域，结果将陆续显示');
        });
    }

    async function loadResources(item, detail, detailRequestId, options = {}) {
        const panel = elements.dialogBody.querySelector('[data-discovery-resource-panel]');
        const list = panel?.querySelector('[data-discovery-resource-list]');
        const sites = elements.dialogBody.querySelector('[data-discovery-resource-sites]');
        if (!panel || !list || !sites) return false;
        const {page: requestedPage = 1, siteId = '', siteIds = [], sortMode = state.resourceSort} = options;
        const resort = options.sortMode != null;
        const append = requestedPage > 1;
        const keepSiteStatuses = append || Boolean(siteId);
        const previousSiteStatuses = state.resourceSiteStatuses;
        const previousContext = state.resourceSearchContext;
        const sameSearchContext = Boolean(previousContext
            && previousContext.item === item
            && previousContext.detail === detail
            && previousContext.detailRequestId === detailRequestId);
        const sourceOrderOffset = append && state.resourceSourceOrder.size
            ? Math.max(...state.resourceSourceOrder.values()) + 1 : 0;
        const preserveExistingResults = sameSearchContext && state.resourceResults.size > 0 && !append;
        const resourceSkeletonShownAt = !keepSiteStatuses && !resort && !preserveExistingResults ? Date.now() : 0;
        if (resourceSkeletonShownAt) list.replaceChildren(resourceLoadingRows());
        const searchPayload = resourceSearchPayload(item, detail, requestedPage, sortMode);
        if (siteId) {
            searchPayload.sites = [siteId];
            searchPayload.retry = true;
        }
        else if (siteIds.length) searchPayload.sites = siteIds;
        const currentSearchSiteIds = searchPayload.sites ? new Set(searchPayload.sites) : null;
        if (!searchPayload.title) {
            list.replaceChildren(emptyPanel('缺少可用于资源检索的标题。'));
            return false;
        }
        state.resourceSearchContext = {item, detail, detailRequestId};
        const pagination = panel.querySelector('[data-resource-pagination]');
        const loadMoreButton = pagination?.querySelector('.discovery-resource-load-more');
        const {controller, resourceSearchRequestId} = beginResourceSearch();
        if (!resort) {
            state.resourceSearchProgress = {phase: 'searching', status: 'pending', text: '正在搜索站点'};
            updateResourceSiteStatuses(panel);
        }
        if (loadMoreButton) {
            loadMoreButton.disabled = true;
            loadMoreButton.textContent = append ? '正在加载更多…' : '正在搜索…';
        }
        let initialized = false;
        let receivedResultCount = 0;
        const receivedResultIds = new Set();
        const pageOwnedIds = new Set();
        let resourceIdsByKey;
        let terminalNoFreshResults = false;
        const consumeSnapshot = async (payload, eventType) => {
            if (!resourceSearchIsCurrent(resourceSearchRequestId, detailRequestId)) return;
            if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
                throw new Error('索引搜索返回了无效结果');
            }
            const firstSnapshot = !initialized;
            if (resort && preserveExistingResults && eventType !== 'complete') return;
            const results = uniqueResourceResults(extractItems(payload));
            const incomingStatuses = resourceSearchSiteStatuses(payload.site_statuses, payload.diagnostics, requestedPage);
            if (resort && firstSnapshot && eventType === 'complete' && !results.length
                && (payload.partial || incomingStatuses.some((site) => ['partial', 'error', 'searching', 'pending'].includes(site.status)))) {
                terminalNoFreshResults = true;
                updateResourceSearchProgress(payload, eventType, 0, currentSearchSiteIds, requestedPage);
                updateResourceSiteStatuses(panel);
                renderResourceNotice({
                    type: 'warning', sortError: true,
                    message: `本轮检索不完整，未取得新结果；已保留 ${state.resourceResults.size} 条现有结果`,
                });
                return;
            }
            if (firstSnapshot && eventType === 'progress' && results.length === 0) {
                state.resourceSiteStatuses = mergeResourceSiteStatuses(incomingStatuses, keepSiteStatuses);
                updateResourceSearchProgress(payload, eventType, receivedResultCount, currentSearchSiteIds, requestedPage);
                updateResourceSiteStatuses(panel);
                return;
            }
            if (firstSnapshot && resourceSkeletonShownAt) {
                const remaining = RESOURCE_SKELETON_MIN_VISIBLE_MS - (Date.now() - resourceSkeletonShownAt);
                if (remaining > 0) await delay(remaining);
                if (!resourceSearchIsCurrent(resourceSearchRequestId, detailRequestId)) return;
            }
            terminalNoFreshResults = firstSnapshot
                && !resort
                && eventType === 'complete'
                && payload.complete === true
                && results.length === 0
                && !append
                && sameSearchContext
                && state.resourceResults.size > 0;
            if (firstSnapshot) {
                initialized = true;
                if (resort) {
                    state.resourceSort = sortMode;
                    state.pendingResourceSort = '';
                    clearResourceSortNotice();
                }
                if (!terminalNoFreshResults && !siteId) {
                    if (!append) {
                        // 首批到达时才冻结当前选择，后续翻页也能找回相同资源。
                        if (resort && sameSearchContext) {
                            state.selectedResourceIds.forEach((id) => {
                                const result = state.resourceResults.get(id);
                                if (result?.resource_key && !resourceResultTerminal(id)) {
                                    state.pendingResourceSelections.set(result.resource_key, resourceSiteKey(result));
                                }
                            });
                        } else {
                            state.pendingResourceSelections.clear();
                        }
                        state.resourceResults.clear();
                        state.resourceSourceOrder.clear();
                        if (!resort) state.activeResourceSiteId = '';
                        state.selectedResourceIds.clear();
                    }
                    state.resourceBatchSummary = '';
                }
            }

            resourceIdsByKey ??= new Map([...state.resourceResults]
                .filter(([, result]) => result.resource_key)
                .map(([id, result]) => [result.resource_key, id]));
            const changedIds = new Set();
            const snapshotIds = new Set();
            const renderedIds = new Set(
                [...list.querySelectorAll('[data-resource-result-id]')]
                    .map((row) => row.dataset.resourceResultId || ''),
            );
            let nextSourceIndex = state.resourceSourceOrder.size
                ? Math.max(...state.resourceSourceOrder.values()) + 1
                : 0;
            results.forEach((incoming) => {
                const resultId = resourceIdsByKey.get(incoming.resource_key) || incoming.result_id;
                if (incoming.resource_key) resourceIdsByKey.set(incoming.resource_key, resultId);
                receivedResultIds.add(resultId);
                snapshotIds.add(resultId);
                const previous = state.resourceResults.get(resultId);
                const restoring = isDownloadableResult(incoming)
                    && state.pendingResourceSelections.get(incoming.resource_key) === resourceSiteKey(incoming)
                    && !state.selectedResourceIds.has(resultId) && !resourceResultTerminal(resultId)
                    && !resourceResultSubmitting(resultId);
                if (previous && isDownloadableResult(previous)
                    && (!isDownloadableResult(incoming) || (!restoring && resourceSiteKey(previous) !== resourceSiteKey(incoming)))) return;
                // 稳定行 ID 保留勾选与提交状态；向服务端提交本轮最新的有效结果引用。
                const result = resultId === incoming.result_id ? incoming
                    : {...incoming, result_id: resultId, downloadResultId: incoming.result_id};
                state.resourceResults.set(resultId, result);
                if (restoring) {
                    state.pendingResourceSelections.delete(result.resource_key);
                    setResourceSelected(resultId, true);
                }

                if (previous) {
                    if (JSON.stringify(previous) !== JSON.stringify(result)) changedIds.add(resultId);
                    return;
                }
                pageOwnedIds.add(resultId);
                state.resourceSourceOrder.set(resultId, nextSourceIndex);
                if (renderedIds.has(resultId)) changedIds.add(resultId);
                nextSourceIndex += 1;
            });

            if (state.resourceSort === 'source_order') {
                [...snapshotIds, ...[...pageOwnedIds].filter((id) => !snapshotIds.has(id))]
                    .filter((id) => pageOwnedIds.has(id))
                    .forEach((id, index) => state.resourceSourceOrder.set(id, sourceOrderOffset + index));
            }

            state.resourceSiteStatuses = mergeResourceSiteStatuses(incomingStatuses, keepSiteStatuses, Boolean(siteId) && eventType === 'complete');
            receivedResultCount = receivedResultIds.size;
            updateResourceSearchProgress(payload, eventType, receivedResultCount, currentSearchSiteIds, requestedPage);
            updateResourceSiteStatuses(panel);
            list.querySelector('[data-resource-filter-empty]')?.remove();
            renderResourceResultsList(changedIds);
            if (terminalNoFreshResults) {
                const incomplete = ['partial', 'error'].includes(state.resourceSearchProgress?.phase);
                renderResourceNotice({
                    type: incomplete ? 'warning' : 'info',
                    message: `${incomplete ? '本轮检索不完整，未取得新结果' : '本轮未取得新结果'}；已保留 ${state.resourceResults.size} 条现有结果`,
                });
            }
            syncResourceControls();
            renderIcons(elements.dialogBody);
        };
        try {
            const completed = await fetch(INDEXER_SEARCH_PATH, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'text/event-stream'},
                body: JSON.stringify(searchPayload),
                signal: controller.signal,
            }).then((response) => consumeIndexerSearchResponse(response, controller.signal, consumeSnapshot));
            if (!resourceSearchIsCurrent(resourceSearchRequestId, detailRequestId)) return false;
            return Boolean(completed && !terminalNoFreshResults);
        } catch (error) {
            if (error.name === 'AbortError') return false;
            const remainingSkeletonTime = RESOURCE_SKELETON_MIN_VISIBLE_MS - (Date.now() - resourceSkeletonShownAt);
            if (resourceSkeletonShownAt && remainingSkeletonTime > 0) await delay(remainingSkeletonTime);
            if (!resourceSearchIsCurrent(resourceSearchRequestId, detailRequestId)) return false;
            const resultCount = state.resourceResults.size;
            if (resort) {
                state.pendingResourceSort = sortMode;
                state.resourceSearchProgress = {
                    phase: 'incomplete',
                    status: resultCount ? 'pending' : 'error',
                    text: '排序刷新失败 · 本次搜索未完成',
                };
                updateResourceSiteStatuses(panel);
                renderResourceNotice({
                    type: 'warning',
                    sortError: true,
                    message: error.isIndexerSearchError
                        ? `综合检索已终止：${error.message}${error.code ? `（${error.code}）` : ''}；已保留 ${resultCount} 条已显示结果`
                        : '排序刷新失败，现有结果已保留。可重试加载新排序的第一页。',
                });
                return false;
            }
            if (append || siteId) state.resourceSiteStatuses = previousSiteStatuses;
            if (error.isIndexerSearchError) {
                state.resourceSearchProgress = {
                    phase: 'incomplete',
                    status: resultCount ? 'pending' : 'error',
                    text: `综合检索已终止 · ${error.message || '本次搜索未完成'}`,
                };
                updateResourceSiteStatuses(panel);
                if (resultCount || initialized) {
                    renderResourceResultsList();
                    renderResourceNotice({
                        type: 'warning',
                        message: `综合检索已终止：${error.message || '本次搜索未完成'}${error.code ? `（${error.code}）` : ''}；已保留 ${resultCount} 条已显示结果`,
                    });
                } else {
                    const failure = node('div', 'discovery-resource-state is-error');
                    failure.append(icon('triangle-alert'), node('span', '', `综合检索已终止：${error.message || '本次搜索未完成'}`));
                    list.replaceChildren(failure);
                    renderIcons(panel);
                }
                return false;
            }
            state.resourceSearchProgress = {
                phase: 'incomplete',
                status: resultCount ? 'pending' : 'error',
                text: '搜索中断 · 本次搜索未完成',
            };
            updateResourceSiteStatuses(panel);
            if (append && !siteId) {
                renderResourceNotice({type: 'warning', message: `更多资源搜索中断，本次未完成；已保留 ${resultCount} 条结果`});
                return false;
            }
            if (siteId) {
                const current = state.resourceSiteStatuses.find((status) => status.site_id === siteId
                    && status.requested_page === requestedPage) || {};
                state.resourceSiteStatuses = mergeResourceSiteStatuses([{
                    ...current,
                    site_id: siteId,
                    site_name: current.site_name || siteId,
                    requested_page: requestedPage,
                    status: 'error',
                    count: resourceSiteResultCount(siteId),
                    message: error.message || '站点检索失败，请稍后重试',
                    code: error.payload?.code || 'unavailable',
                    retryable: true,
                }], true);
                updateResourceSiteStatuses(panel);
                renderResourceNotice({type: 'error', message: `${current.site_name || siteId} 检索失败，其他源站结果已保留`});
                renderIcons(elements.dialogBody);
                return false;
            }
            if (resultCount || initialized) {
                renderResourceResultsList();
                renderResourceNotice({
                    type: resultCount ? 'warning' : 'error',
                    message: `搜索连接中断，本次搜索未完成；已保留 ${resultCount} 条结果`,
                });
                return false;
            }
            state.resourceSiteStatuses = [];
            updateResourceSiteStatuses(panel);
            const failure = node('div', 'discovery-resource-state is-error');
            failure.append(icon('triangle-alert'), node('span', '', '搜索连接中断，本次搜索未完成'));
            const retry = node('button', 'jump-btn discovery-resource-retry', '重试资源检索');
            retry.type = 'button';
            retry.addEventListener('click', () => loadResources(item, detail, detailRequestId));
            failure.append(retry);
            list.replaceChildren(failure);
            renderIcons(panel);
            return false;
        } finally {
            if (resourceSearchRequestId === state.resourceSearchRequestId) {
                state.resourceSearchController = null;
                syncResourcePagination();
            }
        }
    }


    function detailMappingPanel(payload, item, detail, card, mappingPayload = {}) {
        const mapping = mappingPayload.mapping || mappingPayload || payload.mapping || detail.mapping || {};
        if (mapping.tmdb_id || item.tmdb_id || item.mapped_tmdb_id) {
            const mapped = node('section', 'discovery-mapping-panel');
            mapped.append(node('span', 'discovery-eyebrow', 'EXTERNAL LINK'), node('h3', '', `TMDB #${mapping.tmdb_id || item.tmdb_id || item.mapped_tmdb_id}`));
            mapped.append(node('p', '', mapping.confirmed ? '此映射已人工确认。' : '此条目已关联 TMDB，可用于后续资源检索。'));
            return mapped;
        }
        const candidates = asArray(mapping.candidates || payload.candidates || detail.candidates);
        const panel = node('section', 'discovery-mapping-panel');
        panel.append(node('span', 'discovery-eyebrow', 'TMDB MAPPING'), node('h3', '', candidates.length ? '候选映射待确认' : '尚未建立 TMDB 映射'));
        panel.append(node('p', '', candidates.length ? '低置信候选不会自动保存，请核对标题与年份后确认。' : '当前没有可用候选，稍后可再次检查。'));
        if (candidates.length) {
            const list = node('div', 'discovery-map-candidates');
            candidates.forEach((candidate) => list.append(mappingCandidate(candidate, item, card)));
            panel.append(list);
        }
        return panel;
    }

    function renderDetail(payload, item, card, mappingPayload = {}) {
        const detail = payload.detail || payload.item || payload;
        elements.dialogBody.replaceChildren();
        const mappingPanel = detailMappingPanel(payload, item, detail, card, mappingPayload);
        if (state.resourceResultsEnabled) {
            const panel = resourcePanel(item, detail, mappingPayload);
            syncDialogHeader(item, detail, true);
            elements.dialogBody.replaceChildren(panel);
            renderIcons(elements.dialogBody);
            return;
        }

        syncDialogHeader(item, detail, false);
        const layout = node('div', 'discovery-detail-layout');
        const poster = posterElement({...item, ...detail});
        const copy = node('div', 'discovery-detail-copy');
        const head = node('div', 'discovery-detail-head');
        head.append(node('span', 'discovery-detail-source', `${providerLabel(item.provider)} / ${mediaLabel(item.media_type)}`));
        head.append(node('h3', '', detail.title || item.title || '未命名媒体'));
        if (detail.original_title || item.original_title) head.append(node('p', 'discovery-detail-original', detail.original_title || item.original_title));
        copy.append(head);
        copy.append(node('p', 'discovery-detail-overview', detail.overview || detail.summary || item.overview || '暂无剧情简介。'));
        const rawRating = detail.rating ?? item.rating;
        const formattedRating = rawRating !== undefined && rawRating !== null && rawRating !== '' && Number.isFinite(Number(rawRating))
            ? Number(rawRating).toFixed(1)
            : rawRating;
        const fields = node('dl', 'discovery-detail-fields');
        fields.append(
            detailField('年份', detail.year || item.year),
            detailField('评分', formattedRating),
            detailField('上映', detail.release_date || item.release_date),
            detailField('来源 ID', item.external_id || item.id),
        );
        copy.append(fields);
        layout.append(poster, copy);
        elements.dialogBody.append(layout, mappingPanel);
        renderIcons(elements.dialogBody);
    }


    function rememberDetailDates(item, detail) {
        const key = itemKey(item);
        if (itemKey(detail) !== key) return;
        const dates = {};
        const year = String(detail.year || '').trim();
        const releaseDate = String(detail.release_date || '').trim();
        if (/^\d{4}$/.test(year)) dates.year = year;
        if (/^\d{4}(?:[-/.年]|$)/.test(releaseDate)) dates.release_date = releaseDate;
        if (!Object.keys(dates).length) return;
        const fill = candidate => {
            if (itemKey(candidate) !== key) return;
            for (const [field, value] of Object.entries(dates)) {
                if (!String(candidate[field] || '').trim()) candidate[field] = value;
            }
        };
        fill(item);
        // 复用已有的有界视图缓存，不再维护第二套详情 Map 或重建整页卡片。
        for (const view of [state, ...viewSnapshots.values()]) {
            asArray(view.itemsData).forEach(fill);
            asArray(view.sectionsData).forEach(section => sectionItems(section).forEach(fill));
        }
        for (const entry of cardNodes.values()) {
            if (itemKey(entry.item) !== key) continue;
            fill(entry.item);
            const meta = entry.node.querySelector('.discovery-card-source > span:first-child');
            if (meta) meta.textContent = cardMeta(entry.item);
        }
    }

    async function openDetail(item, card) {
        state.detailExitInProgress = false;
        syncDetailCloseCopy();
        state.detailController?.abort();
        resetResourceState();
        syncDialogHeader(null, null, false);
        const controller = new AbortController();
        const detailRequestId = state.detailRequestId + 1;
        state.detailRequestId = detailRequestId;
        state.detailController = controller;
        state.activeCard = card;
        elements.dialogBody.replaceChildren();
        const loading = node('div', 'discovery-dialog-loading');
        loading.classList.toggle('is-resource-workbench', state.resourceResultsEnabled);
        loading.append(icon('loader-circle'), node('span', '', '正在调取媒体档案'));
        elements.dialogBody.append(loading);
        renderIcons(elements.dialogBody);
        document.body.classList.add('discovery-modal-open');
        if (typeof elements.dialog.showModal === 'function' && !elements.dialog.open) elements.dialog.showModal();
        else elements.dialog.setAttribute('open', '');
        try {
            const provider = encodeURIComponent(item.provider || '');
            const mediaType = encodeURIComponent(item.media_type || '');
            const externalId = encodeURIComponent(item.external_id || item.id || '');
            const payload = await api(`/api/discovery/detail/${provider}/${mediaType}/${externalId}`, {}, controller.signal);
            if (detailRequestId !== state.detailRequestId) return;
            const detail = payload.detail || payload.item || payload;
            rememberDetailDates(item, detail);
            const correctedType = item.provider === 'douban' && item.media_type === 'movie'
                && detail.provider === 'douban' && detail.media_type === 'tv'
                && String(detail.external_id) === String(item.external_id || item.id || '');
            const resolvedItem = {
                ...(correctedType ? {} : item),
                ...detail,
                provider: item.provider || detail.provider || '',
                media_type: correctedType ? detail.media_type : item.media_type || detail.media_type || '',
                external_id: item.external_id || item.id || detail.external_id || detail.id || '',
                year: detail.year || item.year || '',
                release_date: detail.release_date || item.release_date || '',
            };
            let mapping = {};
            if (!(detail.tmdb_id || resolvedItem.tmdb_id || resolvedItem.mapped_tmdb_id)) {
                try {
                    mapping = await loadMappingCandidates(resolvedItem, detail, controller.signal);
                } catch (mappingError) {
                    if (mappingError.name === 'AbortError') return;
                    mapping = {candidates: [], error: mappingError.message};
                }
            }
            if (detailRequestId === state.detailRequestId) {
                renderDetail(payload, resolvedItem, card, mapping);
                if (state.resourceResultsEnabled) {
                    if (item.resource_focus && detailRequestId === state.detailRequestId) {
                        focusResourceWorkbench();
                    }
                    await loadResources(resolvedItem, detail, detailRequestId);
                }
            }
        } catch (error) {
            if (error.name === 'AbortError' || detailRequestId !== state.detailRequestId) return;
            elements.dialogBody.replaceChildren(errorPanel(error, () => openDetail(item, card)));
        }
    }

    function cancelActiveDiscoveryLoad() {
        state.controller?.abort();
        state.controller = null;
        state.requestId += 1;
        disconnectInfiniteScroll();
        setBusy(false, false);
        if (state.loadingMore) setLoadingMore(false);
    }

    function activateTab(button) {
        if (button.getAttribute('aria-selected') === 'true' && state.mode !== 'search') return;
        saveCurrentViewSnapshot();
        cancelActiveDiscoveryLoad();
        elements.tabs.querySelectorAll('[role="tab"]').forEach((tab) => {
            const active = tab === button;
            tab.classList.toggle('is-active', active);
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
        });
        state.mode = button.dataset.mode || 'items';
        state.provider = button.dataset.provider || 'all';
        state.mediaType = button.dataset.mediaType || 'all';
        state.category = button.dataset.category || FALLBACK_CATEGORIES[state.provider] || '';
        state.searchQuery = '';
        elements.stage.setAttribute('aria-labelledby', button.id);
        elements.stage.setAttribute('aria-label', '探索内容');
        root.classList.remove('is-search-mode');
        elements.sections.hidden = state.mode !== 'sections';
        elements.grid.hidden = state.mode === 'sections';
        elements.loadMoreRow.hidden = true;
        state.detailController?.abort();

        const cachedKey = tabLastView.get(activeTabKey());
        const cachedSnapshot = cachedKey ? restoreCachedView(cachedKey) : null;
        if (cachedSnapshot) {
            if (snapshotIsFresh(cachedSnapshot)) {
                announce('已恢复最近浏览内容。');
                return;
            }
            void loadActive({preserveContent: true});
            return;
        }

        state.page = 1;
        state.hasMore = false;
        state.appendError = null;
        state.filters = {};
        state.filterDefinitions = [];
        state.statusPayload = null;
        if (state.mode === 'sections') state.sectionsData = [];
        else state.itemsData = [];
        elements.filters.replaceChildren();
        elements.filters.hidden = true;
        const activeTarget = state.mode === 'sections' ? elements.sections : elements.grid;
        delete activeTarget.dataset.globalSkeleton;
        activeTarget.replaceChildren();
        releaseInactiveView();
        void loadActive({preserveContent: false});
    }

    elements.tabs.addEventListener('click', (event) => {
        const button = event.target.closest('[role="tab"]');
        if (button) activateTab(button);
    });

    elements.tabs.addEventListener('keydown', (event) => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        const tabs = [...elements.tabs.querySelectorAll('[role="tab"]')];
        const current = tabs.indexOf(document.activeElement);
        let next = current;
        if (event.key === 'ArrowLeft') next = (current - 1 + tabs.length) % tabs.length;
        if (event.key === 'ArrowRight') next = (current + 1) % tabs.length;
        if (event.key === 'Home') next = 0;
        if (event.key === 'End') next = tabs.length - 1;
        event.preventDefault();
        tabs[next].focus();
    });

    elements.searchForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (state.loading || state.loadingMore) return;
        const query = elements.searchQuery.value.trim();
        if (!query) {
            elements.searchQuery.setCustomValidity('请输入影视名称');
            elements.searchQuery.reportValidity();
            return;
        }
        elements.searchQuery.setCustomValidity('');
        saveCurrentViewSnapshot();
        cancelActiveDiscoveryLoad();
        elements.tabs.querySelectorAll('[role="tab"]').forEach((tab) => {
            tab.classList.remove('is-active');
            tab.setAttribute('aria-selected', 'false');
        });
        state.mode = 'search';
        state.provider = 'all';
        state.mediaType = 'all';
        state.category = '';
        state.searchQuery = query;
        state.page = 1;
        state.hasMore = false;
        state.appendError = null;
        state.filters = {};
        state.filterDefinitions = [];
        elements.filters.replaceChildren();
        elements.filters.hidden = true;
        root.classList.add('is-search-mode');
        elements.stage.removeAttribute('aria-labelledby');
        elements.stage.setAttribute('aria-label', `“${query}”的搜索结果`);
        elements.sections.hidden = true;
        elements.grid.hidden = false;
        elements.loadMoreRow.hidden = true;
        const cachedSnapshot = restoreCachedView(activeViewKey());
        if (cachedSnapshot && snapshotIsFresh(cachedSnapshot)) {
            announce(`已恢复“${query}”的最近搜索结果。`);
            return;
        }
        if (!cachedSnapshot) {
            state.itemsData = [];
            state.statusPayload = null;
            delete elements.grid.dataset.globalSkeleton;
            elements.grid.replaceChildren();
            releaseInactiveView();
        }
        await loadActive({preserveContent: Boolean(cachedSnapshot)});
    });

    elements.searchQuery.addEventListener('input', () => {
        elements.searchQuery.setCustomValidity('');
    });

    async function refreshActive() {
        if (state.loading || state.loadingMore) return false;
        saveCurrentViewSnapshot();
        return loadActive({preserveContent: true});
    }

    async function loadNextPage() {
        if (state.loadingMore || state.loading || !state.hasMore) return false;
        disconnectInfiniteScroll();
        const requestedPage = state.appendError?.page ?? state.page + 1;
        showPaginationControl();
        setLoadingMore(true);
        const loadPromise = loadActive({preserveContent: true, append: true, requestedPage});
        const loadRequestId = state.requestId;
        try {
            return await loadPromise;
        } finally {
            if (state.requestId === loadRequestId) {
                setLoadingMore(false);
                connectInfiniteScroll();
            }
        }
    }

    elements.refresh.addEventListener('click', refreshActive);
    elements.loadMore.addEventListener('click', loadNextPage);

    function restoreDetailFocus() {
        const target = state.activeCard?.querySelector?.('.discovery-card-open') || state.activeCard || elements.searchQuery;
        state.activeCard = null;
        window.requestAnimationFrame(() => {
            const focused = document.activeElement;
            // 新弹窗或用户已移到其它控件时，旧回合的延迟恢复不能再抢焦点。
            if (elements.dialog.open || (focused && focused !== document.body && focused !== target
                && !elements.dialog.contains(focused))) return;
            target?.focus?.({preventScroll: true});
        });
    }

    function finishDetailDialogClose(detailRequestId) {
        if (dialogIsOpen() || detailRequestId !== state.detailRequestId) return;
        document.body.classList.remove('discovery-modal-open');
        state.detailController?.abort();
        state.detailController = null;
        state.detailRequestId += 1;
        resetResourceState();
        elements.dialogBody.replaceChildren();
        syncDialogHeader(null, null, false);
        leaveDetailLocation();
        restoreDetailFocus();
        void flushPendingResourceNotifications();
    }

    function closeDetailDialog() {
        if (!dialogIsOpen()) return;
        const detailRequestId = state.detailRequestId;
        if (typeof elements.dialog.close === 'function') {
            state.dialogCloseRequestIds.push(detailRequestId);
            elements.dialog.close();
        } else {
            elements.dialog.removeAttribute('open');
            finishDetailDialogClose(detailRequestId);
        }
    }

    root.querySelectorAll('[data-discovery-dialog-close]').forEach((button) => {
        button.addEventListener('click', closeDetailDialog);
    });
    elements.dialogNoticeClose.addEventListener('click', hideDialogNotification);
    elements.dialog.addEventListener('click', (event) => {
        if (event.target === elements.dialog) closeDetailDialog();
    });
    elements.dialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        closeDetailDialog();
    });
    elements.dialog.addEventListener('close', () => {
        const detailRequestId = state.dialogCloseRequestIds.shift() ?? state.detailRequestId;
        finishDetailDialogClose(detailRequestId);
    });

    if (profileOnly) {
        document.addEventListener('click', (event) => {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            const link = event.target.closest?.('a[data-media-profile-link]');
            if (!link || link.target === '_blank' || link.hasAttribute('download')) return;
            const identity = detailIdentityFromURL(link.href);
            if (!identity) return;
            event.preventDefault();
            void openDetail(identity, link);
        });
    }

    function setupBackToTop() {
        const button = root.querySelector('#discovery-back-to-top');
        if (!button) return;
        const heading = root.querySelector('#discovery-heading');
        let idleTimer;
        const hide = () => {
            window.clearTimeout(idleTimer);
            if (document.activeElement === button) heading?.focus({preventScroll: true});
            button.hidden = true;
        };
        const scheduleHide = () => {
            window.clearTimeout(idleTimer);
            idleTimer = window.setTimeout(() => {
                // 不在键盘聚焦或鼠标准备点击时移除操作目标。
                if (document.activeElement !== button && !button.matches(':hover')) hide();
            }, 2000);
        };
        window.addEventListener('scroll', () => {
            if (window.scrollY < Math.max(400, window.innerHeight * 0.75) || dialogIsOpen()) {
                hide();
                return;
            }
            button.hidden = false;
            scheduleHide();
        }, {passive: true});
        button.addEventListener('pointerleave', scheduleHide);
        button.addEventListener('blur', scheduleHide);
        button.addEventListener('click', () => {
            hide();
            window.scrollTo({
                top: 0,
                behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
            });
        });
        window.addEventListener('pagehide', hide);
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) hide();
        });
    }

    setupBackToTop();
    const initialDetail = detailIdentityFromLocation();
    if (!profileOnly) loadActive();
    if (initialDetail) openDetail(initialDetail, null);
})();
