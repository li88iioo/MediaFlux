// 订阅页的个人日历。日期按服务端的北京时间解释，浏览器只对 ISO 日历日做运算。
window.createSubscriptionCalendar = function ({apiJSON, node, icon, mediaDetailURL, discoveryEnabled, renderIcons}) {
    const panel = document.getElementById('subscriptionPanelCalendar');
    const find = selector => panel.querySelector(selector);
    const source = find('#fc-source');
    const status = find('#fc-status');
    const progress = find('#fc-progress');
    const dates = find('.fc-dates');
    const items = find('.fc-items');
    const refresh = find('.fc-refresh');
    const weekdays = ['一', '二', '三', '四', '五', '六', '日'];
    const sources = {watchlist: '收藏', media: '媒体订阅', rss: 'RSS'};
    const states = {
        missing: '已播未入库', present: '已入库', downloading: '下载中', processing: '处理中',
        upcoming: '待播', today: '今日播出', review: '待核验', failed: '处理失败', unknown: '库存未核实',
    };
    const filters = {
        active: ['downloading', 'processing'], scheduled: ['upcoming', 'today'],
        attention: ['unknown', 'failed', 'review'],
    };
    const initial = new URLSearchParams(location.search);
    const iso = d => d.toISOString().slice(0, 10);
    const date = value => new Date(value + 'T00:00:00Z');
    const plus = (value, delta) => iso(new Date(+date(value) + delta * 86400000));
    const weekday = value => (date(value).getUTCDay() + 6) % 7;
    const monthDay = value => (date(value).getUTCMonth() + 1) + '月' + date(value).getUTCDate() + '日';
    const pad = number => String(number).padStart(2, '0');
    const episode = item => item.episode != null && item.season != null
        ? 'S' + pad(item.season) + 'E' + pad(item.episode) : '';
    const localDay = () => iso(new Date(Date.now() + 8 * 3600000));
    let today = localDay();
    let focus = initial.get('calendar_day') || today;
    if (!/^(?:19\d\d|20\d\d|2100)-\d\d-\d\d$/.test(focus) || !Number.isFinite(+date(focus)) || iso(date(focus)) !== focus) focus = today;
    let view = initial.get('calendar_view') === 'month' ? 'month' : 'week';
    let data, active = false, controller, timer, failed = false, dayButtons = new Map();

    function storeView() {
        const url = new URL(location.href);
        url.searchParams.set('calendar_day', focus);
        url.searchParams.set('calendar_view', view);
        history.replaceState(history.state, '', url);
    }

    function layout() {
        const monthly = view === 'month';
        const start = monthly ? focus.slice(0, 8) + '01' : plus(focus, -weekday(focus));
        const end = monthly ? plus(plus(start, 31).slice(0, 8) + '01', -1) : plus(start, 6);
        panel.dataset.view = view;
        const year = key => key.slice(0, 4) === today.slice(0, 4) ? '' : key.slice(0, 4) + '年';
        find('#fc-period').textContent = monthly ? focus.slice(0, 4) + ' 年 ' + Number(focus.slice(5, 7)) + ' 月'
            : year(start) + monthDay(start) + ' – ' + (start.slice(0, 4) !== end.slice(0, 4) ? year(end) : '') + monthDay(end);
        panel.querySelectorAll('[data-calendar-view]').forEach(button => {
            button.setAttribute('aria-pressed', String(button.dataset.calendarView === view));
        });
        panel.querySelectorAll('[data-calendar-step]').forEach(button => {
            const prev = button.dataset.calendarStep === '-1';
            button.setAttribute('aria-label', (prev ? '上一' : '下一') + (monthly ? '月' : '周'));
            button.disabled = prev ? start <= '1900-01-01' : end >= '2100-12-31';
        });
        if (dayButtons.has(start) && dayButtons.has(end) && dayButtons.size === (monthly ? date(end).getUTCDate() : 7)) return;
        dayButtons = new Map();
        const grid = document.createDocumentFragment();
        if (monthly) weekdays.forEach(day => grid.append(node('span', 'fc-dow', day)));
        for (let key = start; key <= end; key = plus(key, 1)) {
            const button = node('button', 'fc-day');
            button.type = 'button';
            button.dataset.day = key;
            button.disabled = key > '2100-12-31';
            if (monthly && key === start) button.style.gridColumnStart = String(weekday(key) + 1);
            if (!monthly) button.append(node('small', '', '周' + weekdays[weekday(key)]));
            button.append(node('strong', '', date(key).getUTCDate()), node('span', 'fc-mark'));
            dayButtons.set(key, button);
            grid.append(button);
        }
        dates.replaceChildren(grid);
    }

    function profileLink(series, row, label) {
        const link = node('a', row ? 'fc-search' : 'fc-title');
        link.dataset.mediaProfileLink = '';
        link.href = mediaDetailURL(row ? {...series, season: row.season, episode: row.episode} : series,
            Boolean(row), '/rss#calendar');
        if (row) {
            link.append(icon('search'));
            link.setAttribute('aria-label', '检索资源 ' + series.title + ' ' + episode(row));
        }
        link.append(document.createTextNode(label));
        return link;
    }

    function artwork(series, row) {
        const cover = node('div', 'fc-cover');
        cover.append(icon('clapperboard'));
        const fallbacks = (row.poster_fallback_ids || []).map(id => '/api/subscriptions/calendar/rss/' + id + '/poster');
        const urls = [series.poster_url, row.poster_url, ...fallbacks].filter(Boolean);
        if (urls.length) {
            const image = node('img');
            image.alt = '';
            image.loading = 'lazy';
            image.addEventListener('error', () => {
                if (urls.length) image.src = urls.shift();
                else image.remove();
            });
            image.src = urls.shift();
            cover.append(image);
        }
        return cover;
    }

    function card(row) {
        const series = data.series[row.key];
        const article = node('article', 'fc-card');
        const body = node('div', 'fc-copy');
        const head = node('div', 'fc-card-head');
        const published = row.kind === 'rss';
        const standalone = published && !series.tmdb_id;
        const title = standalone ? row.release_title || row.name : series.title;
        const heading = discoveryEnabled && series.external_id ? profileLink(series, null, title) : node('strong', 'fc-title', title);
        heading.title = title;
        head.append(heading);
        if (row.state !== 'unknown' || !published || episode(row)) {
            head.append(node('span', 'fc-state is-' + row.state, states[row.state]));
        }
        body.append(head);
        const releaseNumber = row.release_episode?.replace(/^E(\d+)$/, (_, n) => '第 ' + Number(n) + ' 集');
        const facts = [episode(row) || releaseNumber, row.resolution, !published && row.name, ...(row.times || [])].filter(Boolean);
        if (facts.length) body.append(node('div', 'fc-facts', facts.join(' · ')));
        const foot = node('div', 'fc-card-foot');
        if (row.published_at) {
            const stamp = row.published_at.slice(11, 16);
            const label = 'RSS 发布' + (stamp ? ' ' + stamp : '') + (row.rss_count > 1 ? ' · ' + row.rss_count + ' 条' : '');
            const releases = row.rss_releases;
            const container = standalone ? foot : body;
            const multiple = releases.length > 1;
            const links = multiple ? node('div', 'fc-card-foot') : container;
            for (const release of releases) {
                const count = release.count > 1 ? '（' + release.count + ' 条）' : '';
                const link = node('a', 'fc-release', multiple ? release.name + count : label);
                link.href = '/rss?subscription_id=' + encodeURIComponent(release.id) + '#rss';
                links.append(link);
            }
            if (multiple) container.append(node('div', 'fc-facts', label), links);
        }
        if (!standalone) foot.append(node('span', '', row.sources.map(key => sources[key]).join(' · ')));
        if (published && !episode(row)) {
            const original = node('details', 'fc-original');
            original.append(node('summary', '', '原始标题'), node('div', '', row.name));
            foot.append(original);
        } else if (row.state === 'missing' && discoveryEnabled && panel.dataset.searchEnabled === 'true'
                && series.tmdb_id && episode(row)) {
            foot.append(profileLink(series, row, '检索资源'));
        } else if (row.request_id && ['downloading', 'processing', 'review', 'failed'].includes(row.state)) {
            const download = node('a', 'fc-search', '下载 #' + row.request_id);
            download.href = '/downloads?view=' + (['failed', 'review'].includes(row.state) ? 'issues' : 'logs');
            foot.append(download);
        }
        body.append(foot);
        article.append(artwork(series, row), body);
        return article;
    }

    function renderNotes() {
        const details = find('.fc-fold');
        const notes = [...(data?.issues || []), ...(data?.unscheduled || [])];
        const lines = notes.filter(({key}) => !source.value || data.series[key].sources.includes(source.value));
        details.hidden = !lines.length || Boolean(status.value && status.value !== 'attention');
        details.querySelector('summary').textContent = '排期与库存说明（' + lines.length + '）';
        details.querySelector('div').replaceChildren(...lines.map(row => {
            const series = data.series[row.key];
            const line = node('p');
            line.append(discoveryEnabled && series.external_id ? profileLink(series, null, series.title)
                : node('strong', '', series.title));
            line.append(node('span', 'fc-note-source', series.sources.map(key => sources[key]).join(' · ')),
                node('span', '', row.reason || row.messages.join('。')));
            return line;
        }));
    }

    function render() {
        const rows = (data?.events || []).filter(row => (!source.value || row.sources.includes(source.value))
            && (!status.value || (filters[status.value] || [status.value]).includes(row.state)));
        const counts = new Map();
        for (const row of rows) counts.set(row.date, (counts.get(row.date) || 0) + 1);
        dayButtons.forEach((button, key) => {
            const count = counts.get(key) || 0;
            button.setAttribute('aria-pressed', String(key === focus));
            button.setAttribute('aria-current', key === today ? 'date' : 'false');
            button.setAttribute('aria-label', monthDay(key) + ' 周' + weekdays[weekday(key)] + '，' + count + ' 项');
            button.querySelector('.fc-mark').textContent = count ? count + ' 项' : '';
        });
        const count = rows.filter(row => row.kind === 'air').length;
        const posts = rows.reduce((n, row) => n + (row.rss_count || 0), 0);
        find('#fc-counts').textContent = data ? (view === 'week' ? '本周' : '本月') + '播出 ' + count + ' 集 · RSS 发布 ' + posts + ' 条' : '';
        find('#fc-heading').textContent = (today === focus ? '今天 · ' : '') + monthDay(focus) + ' 周' + weekdays[weekday(focus)];
        const selected = rows.filter(row => row.date === focus).sort((a, b) =>
            a.kind.localeCompare(b.kind) || (a.published_at || '').localeCompare(b.published_at || '')
            || data.series[a.key].title.localeCompare(data.series[b.key].title, 'zh')
            || a.season - b.season || a.episode - b.episode);
        const previous = new Map([...items.children].map(item => [item.calendarKey, item]));
        const content = selected.map(row => {
            const id = JSON.stringify([row, data.series[row.key]]);
            const existing = previous.get(id);
            if (existing) return existing;
            const article = card(row);
            article.calendarKey = id;
            renderIcons(article);
            return article;
        });
        if (!selected.length) {
            const empty = node('div', 'fc-empty');
            const loading = !data || data.pending;
            const message = failed && !data ? '暂时无法读取追更日历' : loading ? '正在核对排期与库存…'
                : !Object.keys(data.series).length ? '收藏剧集或添加订阅后，可在这里查看排期'
                : status.value || source.value ? '当天没有符合筛选条件的更新' : '当天暂无更新';
            empty.append(icon('calendar-days'), node('span', '', message));
            const another = [...dayButtons.keys()].filter(key => counts.has(key));
            const next = another.find(key => key > focus) || another.at(-1);
            if (next) {
                const jump = node('button', 'fc-jump', '查看 ' + monthDay(next) + ' 的更新');
                jump.type = 'button';
                jump.dataset.day = next;
                empty.append(jump);
            }
            content.push(empty);
            renderIcons(empty);
        }
        for (const [i, entry] of content.entries()) {
            if (items.children[i] !== entry) items.insertBefore(entry, items.children[i] || null);
        }
        while (items.children.length > content.length) items.lastElementChild.remove();
        renderNotes();
    }

    function stop() {
        clearTimeout(timer);
        controller?.abort();
    }

    async function load(force = false, polling = false, jumpToToday = false) {
        stop();
        if (!active) return;
        const {signal} = controller = new AbortController();
        const params = new URLSearchParams({view});
        if (!jumpToToday) params.set('day', focus);
        if (force) params.set('refresh', 'true');
        refresh.disabled = true;
        if (!polling) progress.textContent = '正在核对排期与库存…';
        panel.setAttribute('aria-busy', 'true');
        try {
            const result = await apiJSON('/api/subscriptions/calendar?' + params, {}, signal);
            if (signal.aborted) return;
            if (!result?.series || !Array.isArray(result.events)) throw new Error();
            failed = false;
            const dateChanged = today !== result.today;
            today = result.today;
            if (jumpToToday) {
                focus = today;
                storeView();
            }
            if (jumpToToday || dateChanged) layout();
            // 同一日期范围刷新时保留完整画面，不让逐批返回的部分结果冲掉原卡。
            if (!data || data.start !== result.start || data.end !== result.end || data.pending || !result.pending) {
                data = result;
                render();
            } else if (jumpToToday || dateChanged) {
                render();
            }
            progress.textContent = result.pending ? '还有 ' + result.pending + ' 部正在核对' : '北京时间';
            if (result.pending) timer = setTimeout(() => load(false, true), 1200);
        } catch (error) {
            if (signal.aborted) return;
            failed = true;
            progress.textContent = '读取失败，请刷新重试';
            if (!data) render();
        } finally {
            if (!signal.aborted) {
                refresh.disabled = false;
                panel.setAttribute('aria-busy', 'false');
            }
        }
    }

    function navigate(value, mode = view) {
        const reload = view !== mode || !dayButtons.has(value);
        focus = value;
        view = mode;
        if (reload) {
            failed = false;
            data = null;
        }
        storeView();
        layout();
        render();
        if (reload) void load();
    }

    panel.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        if (button.dataset.day) navigate(button.dataset.day);
        if (button.dataset.calendarView) navigate(focus, button.dataset.calendarView);
        if (button === find('.fc-today')) void load(false, false, true);
        if (button === refresh) void load(true);
        if (button.dataset.calendarStep) {
            const delta = Number(button.dataset.calendarStep);
            if (view === 'week') return navigate(plus(focus, delta * 7));
            const next = new Date(Date.UTC(date(focus).getUTCFullYear(), date(focus).getUTCMonth() + delta, 1));
            const last = new Date(Date.UTC(next.getUTCFullYear(), next.getUTCMonth() + 1, 0)).getUTCDate();
            next.setUTCDate(Math.min(last, date(focus).getUTCDate()));
            navigate(iso(next));
        }
    });
    source.addEventListener('change', render);
    status.addEventListener('change', render);
    return {setActive(value) {
        active = value;
        if (!active) return stop();
        if (view !== 'week' || focus !== today) storeView();
        layout();
        render();
        void load();
    }};
};
