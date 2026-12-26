// Media Agent：唯一 AgentEvent 流的 Web 适配器。
(function () {
    'use strict';

    const page = document.querySelector('.agent-page');
    if (!page) return;

    const consoleNode = page.querySelector('.agent-console');
    const transcript = document.getElementById('agentTranscript');
    const composer = document.getElementById('agentComposer');
    const promptInput = document.getElementById('agentPrompt');
    const promptLimit = Math.max(0, promptInput?.maxLength ?? 0);
    const emptyPlaceholder = promptInput?.placeholder;
    const sendButton = document.getElementById('agentSend');
    const sessionStopButton = document.getElementById('agentStopSession');
    const magnetCancelButton = document.getElementById('agentCancelMagnet');
    const submitSlot = sessionStopButton?.parentElement;
    const attachButton = document.getElementById('agentAttach');
    const newSessionButton = document.getElementById('agentNewSession');
    const mainChatButton = document.getElementById('agentMainChat');
    const replyBar = document.getElementById('agentReplyBar');
    const channelSection = document.getElementById('agentChannels');
    const channelList = document.getElementById('agentChannelList');
    const channelNotice = document.getElementById('agentChannelNotice');
    const searchResults = document.getElementById('agentSearchResults');
    const railBrowse = document.getElementById('agentRailBrowse');
    const GROUP_KEY = 'mediaflux.agent.sidebar.groups.v1';
    const replyText = document.getElementById('agentReplyText');
    const historyButton = document.getElementById('toggleAgentRail');
    const historyRail = document.getElementById('agentHistoryRail');
    const sessionList = document.getElementById('agentSessionList');
    const sessionStatus = document.getElementById('agentSessionStatus');
    const responseStatus = document.getElementById('agentResponseStatus');
    const nextActions = document.getElementById('agentStartActions');
    const nextActionsStatus = document.getElementById('agentStartActionsStatus');
    const newRepliesButton = document.getElementById('agentNewReplies');
    const sessionSearch = document.getElementById('agentSessionSearch');
    const DRAFT_PREFIX = 'mediaflux.agent.drafts.v1.';
    const DRAFT_TTL_MS = 6 * 60 * 60 * 1000;
    const MAX_DRAFTS = 20;
    const REPLY_LIMIT = 2000;
    const DOWNLOAD_RECEIPT_PREFIX = '下载提交回执：';
    const MAGNET_TEXT = /magnet:\?/i;
    const magnetBatch = window.magnetBatch;
    const magnetDialog = magnetBatch?.create(document.getElementById('magnetBatchDialog'), {onReceipt: appendMagnetReceipt});
    let magnetCheck = null;
    let attachmentRead = 0;
    let scopedTrustBar = null;
    let scopedTrustExpiryTimer = null;

    const SESSION_KEY = 'mediaflux.agent.kernel.session.v1';
    const LAYOUT_KEY = 'mediaflux.agent.kernel.layout.v1';
    const restoreNotice = document.getElementById('agentRestoreNotice');
    const restoreText = document.getElementById('agentRestoreText');
    const restoreActions = document.getElementById('agentRestoreActions');
    const SESSION_RE = /^[A-Za-z0-9_-]{16,64}$/;
    const MAX_TRANSCRIPT_ITEMS = 120;
    const MAX_TURN_ACTIVITIES = 80;
    const MAX_REASONING_TEXT = 8000;
    const STREAM_MARKDOWN_INTERVAL_MS = 72;
    const SESSION_POLL_INTERVAL_MS = 1750;
    const SESSION_POLL_MAX_INTERVAL_MS = 8000;
    const RECEIPT_POLL_INTERVAL_MS = 5000;
    const RECEIPT_POLL_MAX_INTERVAL_MS = 30000;
    const RECEIPT_POLL_LIMIT = 2880;
    const RECEIPT_OBSERVATION_MAX_MS = 24 * 60 * 60 * 1000;
    const MAX_MARKDOWN_DEPTH = 4;
    const STREAM_INTERRUPTED_NOTICE = '连接中断，后续结果尚未确认；可刷新会话核对状态，不要重复提交。';
    const CONFIRMATION_STOP_NOTICE = '已停止等待；已提交操作可能继续执行，请核对任务状态。';
    const SESSION_STOP_MESSAGES = {
        stopped: '会话任务已停止，等待中的后台续行已取消。',
        already_stopped: '当前会话没有可停止的活动任务。',
        stopping: '停止请求已受理，仍在等待任务收尾。',
        partially_stopping: '已请求停止可取消的会话任务；部分后台任务不可取消，可能继续运行，请核对任务状态。',
        partial: '已停止可取消的会话任务；部分外部任务不可取消，可能继续运行，请核对任务状态。',
        critical_pending: '已记录停止请求；任务仍在不可中断阶段，请等待收尾并核对状态。',
        superseded: '会话状态已变化，无法确认当前任务已停止，请核对任务状态。',
        stop_unconfirmed: '会话停止尚未确认，任务可能仍在运行；请核对状态或重试停止。',
    };

    let draftScope = '';
    // 页面打开时是否已有记住的会话；没有则启动后进入主要聊天。草稿保存会写入临时会话，不能事后判断。
    const startupHadSession = Boolean(storedSessionId());
    let sessionId = storedSessionId() || createId('session');
    let sessionItems = [];
    let followOutput = true;
    let candidateExpiryTimer = null;
    const memoryDrafts = new Map();
    const sessionEdits = new Set();
    let mainSessionId = '';
    let replyDraft = '';
    let replyCandidateRef = '';
    let composingPrompt = false;
    let viewingChannel = '';
    // 宽屏常驻会话栏；窄屏收为抽屉。
    const railDocked = window.matchMedia?.('(min-width: 901px)') || null;
    let activeRequest = null;
    let elapsedTimer = null;
    const receiptObservationWindows = new Map();
    let receiptResumeNeeded = false;
    let receiptResumeInFlight = false;
    let receiptResumeRequested = false;
    let historyController = null;
    let sessionLoadGeneration = 0;
    let sessionSnapshotRequest = 0;
    let sessionNavigationGeneration = 0;
    let busy = false;
    let busyOwner = null;
    const approvalDiscards = new Map();
    let pendingSessionEffects = false;
    const sessionStopOwners = new Map();
    let initialRestore = consoleNode?.dataset.initialRestore === 'true';
    let startupAttempt = 0;
    let startupController = null;

    function createId(prefix) {
        let value = '';
        if (globalThis.crypto?.randomUUID) {
            value = globalThis.crypto.randomUUID().replaceAll('-', '');
        } else if (globalThis.crypto?.getRandomValues) {
            const bytes = new Uint8Array(24);
            globalThis.crypto.getRandomValues(bytes);
            value = Array.from(bytes, (item) => item.toString(16).padStart(2, '0')).join('');
        } else {
            value = `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
        }
        return `${prefix}_${value}`.replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64);
    }

    function storedSessionId() {
        try {
            const key = draftScope ? `${SESSION_KEY}.${draftScope}` : SESSION_KEY;
            const value = localStorage.getItem(key) || '';
            return SESSION_RE.test(value) ? value : '';
        } catch (_) { return ''; }
    }

    function rememberSession(value) {
        if (sessionId !== value) renderScopedTrust(null);
        sessionId = value;
        try {
            localStorage.setItem(SESSION_KEY, value);
            if (draftScope) localStorage.setItem(`${SESSION_KEY}.${draftScope}`, value);
        } catch (_) { /* private mode */ }
        syncMainChatButton();
    }

    function clipText(value, limit) {
        const text = String(value || '').slice(0, limit);
        // DOM maxlength 按 UTF-16 计数；截断时不要把 emoji 的代理对切成非法 JSON 文本。
        return /[\uD800-\uDBFF]$/.test(text) ? text.slice(0, -1) : text;
    }

    function classifyPublicTask(task) {
        if (task === null || task === undefined) return 'untracked';
        const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
        const text = value => typeof value === 'string' && value.length > 0;
        if (!object(task) || !Number.isInteger(task.v) || task.v !== 1
            || !text(task.task_id) || !Number.isInteger(task.epoch) || task.epoch <= 0
            || !Number.isInteger(task.revision) || task.revision <= 0
            || task.acceptance_scope !== 'declared_obligations'
            || !['partial', 'blocked', 'complete', 'cancelled'].includes(task.status)
            || !text(task.root_goal) || !Array.isArray(task.obligations) || !task.obligations.length) return 'unknown';
        const ids = new Set(), pending = new Set();
        for (const item of task.obligations) {
            if (!object(item) || !text(item.id) || ids.has(item.id) || !text(item.description)
                || item.required !== true || !['pending', 'blocked', 'verified'].includes(item.state)) return 'unknown';
            ids.add(item.id);
            if (item.state !== 'verified') pending.add(item.id);
        }
        const remaining = task.remaining_obligation_ids;
        if (!Array.isArray(remaining) || !remaining.every(value => typeof value === 'string')
            || new Set(remaining).size !== remaining.length || remaining.length !== pending.size
            || !remaining.every(id => pending.has(id)) || !Array.isArray(task.blockers)
            || !task.blockers.every(item => object(item) && text(item.text))) return 'unknown';
        if (task.status === 'complete' && (remaining.length || task.blockers.length)) return 'unknown';
        return task.status;
    }

    function taskVerificationView(task, status) {
        const scoped = task?.verification_scope === 'scoped_contracts';
        const verified = status === 'complete' && scoped && (task?.declared_checks_verified ?? task?.goal_verified) === true;
        return {
            scope: verified ? 'verified' : scoped ? 'scoped_contracts' : 'receipt_only',
            completeLabel: verified ? '已核验约定结果' : '检查记录已齐备',
            detail: verified
                ? '已按记录的对象、查询范围和预期结果完成核验；未列入检查项的后续操作仍需另行核对。'
                : scoped
                    ? '按记录的对象、查询范围和预期结果核验；尚未取得全部结果证明。'
                    : '这些检查项只记录已取得的读取回执；完整业务目标仍需核验。',
        };
    }

    function clearTaskSnapshot() {
        updateTaskRecoverySnapshot(null);
        document.getElementById('agentTaskSnapshot')?.remove();
    }

    function placeTaskSnapshot(panel = document.getElementById('agentTaskSnapshot')) {
        if (!panel) return;
        if (consoleNode?.classList.contains('is-empty')) {
            const startPanel = consoleNode.querySelector('.agent-start-panel');
            if (startPanel && panel.parentElement !== startPanel) startPanel.prepend(panel);
        } else if (composer && panel.nextElementSibling !== composer) {
            composer.before(panel);
        }
    }

    function renderTaskSnapshot(task) {
        updateTaskRecoverySnapshot(task);
        const status = classifyPublicTask(task);
        if (status === 'untracked') {
            document.getElementById('agentTaskSnapshot')?.remove();
            return;
        }
        const verification = taskVerificationView(task, status);
        const labels = {
            complete: verification.completeLabel, partial: `${task?.remaining_obligation_ids?.length} 项待核验`,
            blocked: '任务有阻塞', cancelled: '任务已取消', unknown: '任务进度待核对',
        };
        let panel = document.getElementById('agentTaskSnapshot');
        if (!panel) {
            panel = element('details', 'agent-task-snapshot');
            panel.id = 'agentTaskSnapshot';
            panel.append(element('summary', ''), element('div', 'agent-task-details'));
        }
        const taskId = status === 'unknown' ? '' : task.task_id;
        if (panel.dataset.taskId !== taskId) panel.open = false;
        panel.dataset.taskId = taskId;
        panel.dataset.taskStatus = status;
        panel.dataset.verificationScope = status === 'unknown' ? 'unknown' : verification.scope;
        panel.firstElementChild.textContent = labels[status];
        const details = panel.lastElementChild;
        const scrollTop = details.scrollTop;
        if (status === 'unknown') {
            details.replaceChildren(element('p', '', '暂时无法读取任务进度，请核对会话记录后再继续。'));
        } else {
            details.replaceChildren(element('p', '', `目标：${clipText(task.root_goal, 240)}`));
            details.append(element('p', 'text-muted', verification.detail));
            const remaining = new Set(task.remaining_obligation_ids);
            const descriptions = task.obligations.filter(item => remaining.has(item.id));
            descriptions.slice(0, 4).forEach(item => details.append(element('p', '', `待核验：${clipText(item.description, 240)}`)));
            task.blockers.slice(0, 3).forEach(item => details.append(element('p', '', `阻塞：${clipText(item.text, 240)}`)));
            if (descriptions.length > 4 || task.blockers.length > 3) details.append(element('p', 'text-muted', '仅显示部分检查项与阻塞。'));
        }
        placeTaskSnapshot(panel);
        details.scrollTop = scrollTop;
    }

    function consumeTerminalTask(event) {
        if (!isTerminalEvent(event)) return;
        const task = event.payload?.task;
        // 准入拒绝没有任务快照，保留已知任务，结束后重新读取恢复状态。
        if (event.type !== 'turn.failed' || task != null) renderTaskSnapshot(task);
    }

    function readDrafts() {
        if (!draftScope) return {};
        try {
            const value = JSON.parse(sessionStorage.getItem(DRAFT_PREFIX + draftScope) || '{}');
            if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
            return Object.fromEntries(Object.entries(value).filter(([id, draft]) =>
                SESSION_RE.test(id) && typeof draft?.text === 'string' && draft.text.length <= promptLimit &&
                Number.isFinite(draft.updated_at) && draft.updated_at <= Date.now() &&
                Date.now() - draft.updated_at < DRAFT_TTL_MS
            ).sort((a, b) => b[1].updated_at - a[1].updated_at).slice(0, MAX_DRAFTS));
        } catch (_) { return {}; }
    }

    function saveDraft() {
        const value = promptInput?.value || '';
        const magnet = MAGNET_TEXT.test(value);
        const text = magnet ? value : clipText(value, promptLimit);
        memoryDrafts.set(sessionId, text);
        if (memoryDrafts.size > MAX_DRAFTS) memoryDrafts.delete(memoryDrafts.keys().next().value);
        if (!draftScope) return;
        const drafts = readDrafts();
        const looksSensitive = /(?:password|passwd|api[_-]?key|secret|token|cookie|authorization|密码|密钥|令牌)\s*[:=]/i.test(text) || /-----BEGIN [A-Z ]*PRIVATE KEY-----/.test(text);
        if (text && text.length <= promptLimit && !looksSensitive && (!magnet || standaloneMagnet(text))) {
            drafts[sessionId] = {text, updated_at: Date.now()};
        } else delete drafts[sessionId];
        const bounded = Object.fromEntries(Object.entries(drafts)
            .sort((a, b) => b[1].updated_at - a[1].updated_at).slice(0, MAX_DRAFTS));
        try { sessionStorage.setItem(DRAFT_PREFIX + draftScope, JSON.stringify(bounded)); } catch (_) { /* storage optional */ }
        rememberSession(sessionId);
    }

    function removeDraft(id) {
        memoryDrafts.delete(id);
        if (!draftScope) return;
        const drafts = readDrafts();
        delete drafts[id];
        try { sessionStorage.setItem(DRAFT_PREFIX + draftScope, JSON.stringify(drafts)); } catch (_) { /* storage optional */ }
    }

    function restoreDraft() {
        if (!promptInput) return;
        promptInput.value = memoryDrafts.has(sessionId)
            ? memoryDrafts.get(sessionId) : (readDrafts()[sessionId]?.text || '');
        resizePrompt();
    }

    function configureDraftScope(value) {
        if (typeof value !== 'string' || !/^[a-f0-9]{32,64}$/.test(value) || draftScope === value) return false;
        // 首次鉴权响应前输入的内容属于当前页面，不被迟到的持久草稿覆盖。
        let typed = String(promptInput?.value || '');
        const accountChanged = Boolean(draftScope);
        if (accountChanged) {
            clearTaskSnapshot();
            stopInitialRestore();
            // 同一页面的登录主体改变时，不把旧主体的请求、内存或输入传给新主体。
            ++sessionLoadGeneration;
            ++sessionNavigationGeneration;
            invalidateActiveRequest();
            approvalDiscards.clear();
            pendingSessionEffects = false;
            setBusy(false);
            expireCandidateCards();
            memoryDrafts.clear();
            typed = '';
            if (promptInput) promptInput.value = '';
            setReply('');
            clearDownloadCards();
            transcript?.replaceChildren();
            lastUserAt = 0;
            followOutput = true;
            if (newRepliesButton) newRepliesButton.hidden = true;
        }
        draftScope = value;
        if (accountChanged) sessionId = storedSessionId() || createId('session');
        const scopedSession = storedSessionId();
        if (!busy && !typed && scopedSession) sessionId = scopedSession;
        if (!typed && !busy) restoreDraft();
        saveDraft();
        if (accountChanged) setConsoleEmpty(true);
        return accountChanged;
    }

    function fillDraft(text, replyTo, candidateRef = '') {
        const value = clipText(String(text || '').trim(), promptLimit);
        if (!promptInput || !value) return;
        if ((promptInput.value.trim() && promptInput.value.trim() !== value)
            || (replyTo !== undefined && replyDraft && (replyDraft !== replyTo || replyCandidateRef !== candidateRef))) {
            announce(responseStatus, '输入框已有草稿，请先发送或清空后再选择。');
            window.showToast?.('已保留输入框中的草稿，请先发送或清空后再选择', 'warning');
            promptInput.focus();
            return;
        }
        promptInput.value = value;
        if (replyTo !== undefined) setReply(replyTo, candidateRef);
        saveDraft();
        resizePrompt();
        promptInput.focus();
    }

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function icon(name) {
        const node = document.createElement('i');
        node.setAttribute('data-lucide', name);
        node.setAttribute('aria-hidden', 'true');
        return node;
    }

    function renderIcons(root) {
        window.renderLucideIcons?.(root || page);
    }

    function announce(node, value) {
        if (node) node.textContent = String(value || '');
    }

    function setConsoleEmpty(empty) {
        consoleNode?.classList.toggle('is-empty', Boolean(empty));
        if (viewingChannel && channelNotice) {
            announce(channelNotice.querySelector('strong'), empty ? '暂无可显示的消息' : '只能查看');
            announce(channelNotice.querySelector('small'), empty
                ? '此会话仅供查看，请在 Telegram 中继续对话。'
                : '消息已从 Telegram 同步，请在 Telegram 中继续这个对话。');
        }
        placeTaskSnapshot();
        if (!initialRestore) {
            try { localStorage.setItem(LAYOUT_KEY, JSON.stringify({session_id: sessionId, mode: empty ? 'empty' : 'conversation'})); } catch (_) { /* 可选布局提示。 */ }
        }
        if (promptInput) promptInput.placeholder = empty ? emptyPlaceholder : promptInput.dataset.activePlaceholder;
        resizePrompt();
    }

    function transcriptNearBottom() {
        return !transcript || transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 140;
    }

    function syncScrollPill(show = !followOutput) {
        if (!newRepliesButton || !transcript) return;
        if (!show) {
            newRepliesButton.hidden = true;
            return;
        }
        // 按视口下方实际剩余的消息计数，不随流式片段累加。
        const limit = transcript.getBoundingClientRect().bottom;
        const below = [...transcript.querySelectorAll('.agent-message')]
            .filter(node => node.getBoundingClientRect().top >= limit - 1).length;
        const label = newRepliesButton.querySelector('span');
        if (label) label.textContent = below ? `${below} 条消息` : '回到底部';
        newRepliesButton.setAttribute('aria-label', below ? `回到底部，下方还有 ${below} 条消息` : '回到底部');
        newRepliesButton.hidden = false;
    }

    function scrollToBottom(force = false) {
        if (!transcript) return;
        if (!force && (!followOutput || transcript.querySelector('.agent-process-toggle[aria-expanded="true"]'))) {
            syncScrollPill(true);
            return;
        }
        if (force) followOutput = true;
        if (newRepliesButton) newRepliesButton.hidden = true;
        transcript.scrollTop = transcript.scrollHeight;
        requestAnimationFrame(() => {
            if (followOutput && !transcript.querySelector('.agent-process-toggle[aria-expanded="true"]')) transcript.scrollTop = transcript.scrollHeight;
        });
    }

    function pruneTranscript() {
        if (!transcript) return;
        while (transcript.children.length > MAX_TRANSCRIPT_ITEMS) {
            removeTranscriptItem(transcript.firstElementChild);
        }
    }

    function appendMessage(role, {recovered = false, scroll = true, before = null} = {}) {
        const item = element('article', `agent-message agent-message-${role}`);
        if (recovered) item.classList.add('is-recovered');
        item.setAttribute('aria-label', role === 'user' ? '你的消息' : role === 'download' ? '下载提交' : '助手回复');
        const body = element('div', 'agent-message-body');
        item.append(body);
        if (role === 'assistant') {
            // 悬停或聚焦时出现“回复”，引用这条回复的正文继续追问。
            const reply = element('button', 'agent-message-reply');
            reply.type = 'button';
            reply.dataset.replyMessage = '';
            reply.setAttribute('aria-label', '回复这条消息');
            reply.title = '回复';
            reply.append(icon('reply'));
            item.append(reply);
            renderIcons(reply);
        }
        transcript?.insertBefore(item, before);
        pruneTranscript();
        setConsoleEmpty(false);
        if (scroll) scrollToBottom(true);
        return {item, body};
    }

    const SEPARATOR_GAP_SECONDS = 30 * 60;
    let lastUserAt = 0;

    function timeLabel(seconds) {
        const date = new Date(seconds * 1000);
        const now = new Date();
        const time = new Intl.DateTimeFormat('zh-CN', {hour: 'numeric', minute: '2-digit'}).format(date);
        if (date.toDateString() === now.toDateString()) return time;
        const day = new Intl.DateTimeFormat('zh-CN', {
            ...(date.getFullYear() === now.getFullYear() ? {} : {year: 'numeric'}), month: 'long', day: 'numeric',
        }).format(date);
        return `${day} ${time}`;
    }

    // 与上一条用户消息相隔半小时以上（或跨天）时插入居中的时间分隔；无时间的旧消息不分隔。
    function appendTimeSeparator(seconds, before) {
        if (!Number.isFinite(seconds) || seconds <= 0) return;
        const previous = lastUserAt;
        lastUserAt = seconds;
        if (previous && seconds - previous < SEPARATOR_GAP_SECONDS
            && new Date(previous * 1000).toDateString() === new Date(seconds * 1000).toDateString()) return;
        const separator = element('div', 'agent-time-separator', timeLabel(seconds));
        separator.setAttribute('role', 'separator');
        transcript?.insertBefore(separator, before ?? null);
    }

    function appendUser(text, {replyTo = '', at = 0, ...options} = {}) {
        appendTimeSeparator(Number(at), options.before);
        const view = appendMessage('user', options);
        if (replyTo) {
            const quote = element('button', 'agent-message-quote');
            quote.type = 'button';
            quote.dataset.quoteJump = replyTo.slice(0, 300);
            quote.title = '定位到被回复的消息';
            const label = element('small', '');
            const caption = replyTo.startsWith(DOWNLOAD_RECEIPT_PREFIX) ? '引用下载回执' : '回复了 Media Agent';
            label.append(icon('reply'), document.createTextNode(caption));
            quote.append(label, element('span', '', clipText(replyTo.replace(/\s+/g, ' '), 160)));
            view.body.append(quote);
            renderIcons(quote);
        }
        view.body.append(element('p', '', text));
        return view;
    }

    function jumpToQuoted(text) {
        const needle = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 60);
        if (!needle || !transcript) return;
        const downloadReceipt = needle.startsWith(DOWNLOAD_RECEIPT_PREFIX);
        const items = transcript.querySelectorAll(downloadReceipt ? '[data-download-receipt]' : '.agent-message-assistant');
        const target = [...items].find(node => {
            const content = downloadReceipt ? node.dataset.downloadReceipt
                : [...node.querySelectorAll('.agent-narrative')].map(item => item.innerText).join(' ');
            return content.replace(/\s+/g, ' ').includes(needle);
        });
        if (!target) {
            announce(responseStatus, '被回复的消息已不在当前记录中');
            return;
        }
        target.scrollIntoView({block: 'center', behavior: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'});
        target.classList.remove('is-quoted');
        void target.offsetWidth;
        target.classList.add('is-quoted');
        setTimeout(() => target.classList.remove('is-quoted'), 1600);
    }

    let downloadCardCount = 0;
    let downloadReceiptOrder = 0;
    const downloadCards = new Map();

    function standaloneMagnet(text) {
        const url = text.trim();
        return /^magnet:\?[^\s<>"`，；、。！？【】（）]+$/i.test(url) && !MAGNET_TEXT.test(url.slice(8)) ? url : '';
    }

    function quotedMagnet(text) {
        const value = text.trim();
        return value.startsWith('`') && value.endsWith('`') && standaloneMagnet(value.slice(1, -1));
    }

    function guangyaShareLink(text) {
        const match = String(text || '').match(/https?:\/\/[^\s<>]+/i);
        if (!match) return '';
        try {
            const url = new URL(match[0].replace(/[.,，。;；)）\]]+$/, ''));
            const host = url.hostname.toLowerCase().replace(/\.$/, '');
            return (host === 'guangyapan.com' || host.endsWith('.guangyapan.com'))
                && /\/(?:s|share)\/[A-Za-z0-9][A-Za-z0-9_-]*(?:\/|$)/i.test(decodeURIComponent(url.pathname))
                ? url.href : '';
        } catch (_) { return ''; }
    }

    function registerDownloadCard(node, lifecycle) {
        downloadCards.set(node, lifecycle);
        return () => downloadCards.has(node) && node.isConnected;
    }

    function removeTranscriptItem(node) {
        const card = downloadCards.get(node);
        downloadCards.delete(node);
        card?.dispose?.();
        node.remove();
    }

    function clearDownloadCards() {
        cancelMagnetCheck();
        attachmentRead += 1;
        magnetDialog?.close({restoreFocus: false, detach: true});
        for (const node of downloadCards.keys()) removeTranscriptItem(node);
    }

    function recentDownloadRequestIds(targetSessionId) {
        const receipts = [...downloadCards].flatMap(([node, card]) =>
            node.isConnected && card.sessionId === targetSessionId && card.receipt ? [card.receipt] : []);
        // 同一编号出现多次时，取最近一次回执的位置，再按回执顺序发送。
        receipts.sort((first, second) => second.order - first.order);
        return [...new Set(receipts.map(receipt => receipt.requestId))].slice(0, 8).reverse();
    }

    function dismissDownloadCard(node) {
        removeTranscriptItem(node);
        setConsoleEmpty(!transcript?.childElementCount);
    }

    function appendMagnetReceipt(result) {
        const view = appendMessage('download');
        registerDownloadCard(view.item, {sessionId});
        const card = element('section', 'agent-download-card');
        const link = element('a', 'jump-btn', '查看下载记录');
        link.href = result.failed ? '/downloads?view=issues' : '/downloads?view=logs';
        card.append(element('strong', 'agent-download-title', '磁力导入回执'),
            element('p', 'agent-download-meta', '已提交 ' + result.submitted + ' 条 · 未全部受理 ' + result.failed
                + ' 条 · 跳过 ' + result.skipped + ' 条'), link);
        view.body.append(card);
        scrollToBottom();
    }

    // 与 Telegram 共用分享快照及幂等转存接口；选择和确认由用户完成，不调用模型。
    async function createShareCard(url) {
        const view = appendMessage('download');
        view.item.setAttribute('aria-label', '光鸭分享转存');
        const card = element('section', 'agent-download-card agent-share-card');
        const status = element('p', 'agent-download-meta', '正在解析分享…');
        status.setAttribute('role', 'status');
        const selection = element('p', 'agent-download-meta');
        const files = element('div', 'agent-share-files');
        const controls = element('div', 'agent-download-actions');
        const actions = element('div', 'agent-download-actions');
        const button = (parent, label, primary = false) => {
            const node = element('button', primary ? 'agent-download-submit' : 'agent-download-cancel', label);
            node.type = 'button'; parent.append(node); return node;
        };
        const previous = button(controls, '上一页'), next = button(controls, '下一页');
        const all = button(controls, '全选'), none = button(controls, '全不选');
        const targetButton = button(card, '选择目标目录');
        targetButton.classList.add('agent-share-target');
        const submit = button(actions, '确认转存', true), cancel = button(actions, '取消');
        const retry = button(actions, '重新解析');
        const review = element('a', 'jump-btn', '查看下载记录');
        review.href = '/downloads';
        actions.append(review);
        card.prepend(element('strong', 'agent-download-title', '光鸭分享转存'), status, selection, files, controls);
        card.append(actions);
        view.body.append(card);
        let preview = null, selected = new Set(), pageIndex = 0, target = null;
        let pending = false, finished = false, mayRetry = false, expiresAt = 0, timer = null, picker = null;
        const readController = new AbortController();
        const alive = registerDownloadCard(view.item, {
            dispose() {
                readController.abort(); clearTimeout(timer); picker?.close({restoreFocus: false});
            },
            resume() {
                if (preview && !pending && !finished && Date.now() >= expiresAt) expire();
            },
        });
        function update() {
            const items = preview?.files || [], available = Boolean(preview && !pending && !finished);
            selection.textContent = preview ? `文件页：${pageIndex + 1}/${Math.max(1, Math.ceil(items.length / 8))} · 已选择 ${selected.size} / ${items.length}` : '';
            targetButton.textContent = target ? `目标目录：${target.name}` : '选择目标目录';
            targetButton.disabled = !available;
            all.disabled = none.disabled = !available;
            previous.hidden = next.hidden = items.length <= 8;
            previous.disabled = !available || pageIndex === 0;
            next.disabled = !available || (pageIndex + 1) * 8 >= items.length;
            submit.disabled = !available || !selected.size || !target;
            submit.textContent = pending && preview ? '正在转存…' : '确认转存';
            cancel.disabled = pending && Boolean(preview);
            cancel.textContent = finished ? '关闭' : '取消';
            retry.hidden = pending || !mayRetry;
            review.hidden = !finished;
            files.querySelectorAll('input').forEach(input => { input.disabled = !available; input.checked = selected.has(input.value); });
        }
        function renderFiles() {
            files.replaceChildren(...(preview?.files || []).slice(pageIndex * 8, (pageIndex + 1) * 8).map(file => {
                const label = element('label', 'agent-share-file');
                const check = element('input'); check.type = 'checkbox'; check.value = String(file.id);
                const name = element('span', '', `${file.is_dir ? '目录' : '文件'}：${file.name}`);
                name.title = String(file.name || '');
                label.append(check, name);
                check.addEventListener('change', () => { check.checked ? selected.add(check.value) : selected.delete(check.value); update(); });
                return label;
            }));
            update();
        }
        async function inspect() {
            pending = true; finished = false; mayRetry = false; preview = null; pageIndex = 0;
            clearTimeout(timer); card.classList.remove('is-error', 'is-done');
            status.textContent = '正在解析分享…'; renderFiles();
            try {
                const result = await fetchJSON('/api/share/inspect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({url}), signal: readController.signal});
                if (!alive()) return;
                if (!result.preview_id || !Array.isArray(result.files) || !result.files.length) throw new Error('分享中没有可转存文件');
                preview = result; selected = new Set(result.files.map(file => String(file.id)));
                target = result.target_id !== undefined ? {id: String(result.target_id), name: String(result.target_name || '根目录')} : null;
                expiresAt = Date.now() + Number(result.expires_in || 0) * 1000;
                status.textContent = '选择需要转存的文件或目录后确认。';
                timer = setTimeout(() => { if (alive() && !pending && !finished) expire(); }, Math.max(0, expiresAt - Date.now()));
            } catch (error) {
                if (!alive()) return;
                mayRetry = true; status.textContent = error?.message || '解析失败，请重试'; card.classList.add('is-error');
            } finally { if (alive()) { pending = false; renderFiles(); } }
        }
        function expire() {
            finished = true; mayRetry = true; picker?.close();
            status.textContent = '预览已过期，请重新解析后转存。'; update();
        }
        async function followRequest(id, attempts = 0) {
            if (!alive()) return;
            try {
                const result = await fetchJSON(`/api/share/requests/${encodeURIComponent(id)}`, {signal: readController.signal});
                if (!alive()) return;
                if (result.terminal) {
                    status.textContent = result.success ? `转存成功 · 目标目录：${result.target_dir_name || target.name}` : (result.error || '转存未完成，请在下载记录中核对');
                    card.classList.toggle('is-done', Boolean(result.success));
                    card.classList.toggle('is-error', !result.success);
                } else if (attempts < 44) timer = setTimeout(() => followRequest(id, attempts + 1), 2000);
                else status.textContent = `请求 #${id} 仍在处理，请在下载记录中查看。`;
            } catch (_) { if (alive()) status.textContent = `请求 #${id} 状态待确认，请在下载记录中核对，勿重复提交。`; }
            if (alive()) update();
        }
        all.addEventListener('click', () => { selected = new Set(preview.files.map(file => String(file.id))); update(); });
        none.addEventListener('click', () => { selected.clear(); update(); });
        previous.addEventListener('click', () => { pageIndex -= 1; renderFiles(); });
        next.addEventListener('click', () => { pageIndex += 1; renderFiles(); });
        cancel.addEventListener('click', () => dismissDownloadCard(view.item));
        retry.addEventListener('click', inspect);
        targetButton.addEventListener('click', () => {
            if (Date.now() >= expiresAt) { expire(); return; }
            picker = window.openGuangYaDirectoryPicker({modalId: 'agentShareDirectory', title: '选择转存目标目录', trigger: targetButton, preserveWhileLoading: true,
                allowLogicalRoot: true,
                onSelect: directory => { if (alive() && !finished && !pending) { target = {id: String(directory.id), name: String(directory.name)}; update(); } },
            });
        });
        submit.addEventListener('click', async () => {
            if (pending || finished || !selected.size || !target) return;
            if (Date.now() >= expiresAt) { expire(); return; }
            pending = true; clearTimeout(timer); picker?.close(); update();
            const body = {preview_id: preview.preview_id, file_ids: [...selected], target_dir_id: target.id, target_dir_name: target.name};
            try {
                // 已确认的转存继续由服务端结算。卡片释放后通过 alive() 丢弃回包。
                const result = await fetchJSON('/api/share/restore', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
                if (!alive()) return;
                finished = true;
                if (result.success === true) {
                    status.textContent = `${result.duplicate ? '已转存，请勿重复提交' : `转存成功 · ${result.count} 项`} · 目标目录：${result.target_dir_name || target.name}`;
                    card.classList.add('is-done');
                } else if (result.accepted && result.request_id) {
                    status.textContent = '转存请求已受理，正在核对结果…';
                    void followRequest(result.request_id);
                } else status.textContent = '提交状态待确认，请在下载记录中核对，勿重复提交。';
            } catch (error) {
                if (!alive()) return;
                finished = true; card.classList.add('is-error');
                mayRetry = error?.status === 410 || error?.status === 400;
                status.textContent = error?.status === 410 || error?.status === 400 ? error.message : `提交状态待确认，请在下载记录中核对，勿重复提交。${error?.message || ''}`;
                // 无法确定服务器是否已受理时只查询/核对，不提供再建请求的按钮。
                if (error?.status !== 410 && error?.status !== 400) {
                    if (error?.payload?.request_id) void followRequest(error.payload.request_id);
                }
            } finally { if (alive()) { pending = false; update(); } }
        });
        await inspect();
        if (alive()) scrollToBottom(true);
    }

    function formatBytes(value) {
        let size = Number(value) || 0;
        const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
        let unit = 0;
        while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
        return `${size >= 10 || unit === 0 ? Math.round(size) : size.toFixed(1)} ${units[unit]}`;
    }

    function directDownloadForm(source, option = null) {
        const form = new FormData();
        if (source.file) form.append('file', source.file, source.file.name);
        else form.append('url', source.url);
        if (option) form.append('target', option.target);
        if (option && 'nsfw_source_id' in option) form.append('nsfw_source_id', option.nsfw_source_id);
        if (option && 'gy_target_dir' in option) form.append('expected_gy_target_dir', option.gy_target_dir);
        if (option?.target_revision) form.append('expected_target_revision', option.target_revision);
        return form;
    }

    // 种子附件和独立磁力链接先预检，由用户选目标后提交下载。
    // 目标顺序与名称由服务端统一给出，与 Telegram 选择卡一致（含 NSFW 专用来源）。
    async function createDownloadCard(source) {
        const view = appendMessage('download');
        const controller = new AbortController();
        const lifecycle = {sessionId, dispose: () => controller.abort()};
        const alive = registerDownloadCard(view.item, lifecycle);
        const card = element('section', 'agent-download-card');
        const heading = element('strong', 'agent-download-title', source.file ? source.file.name : '磁力链接');
        const meta = element('p', 'agent-download-meta', '正在解析…');
        meta.setAttribute('role', 'status');
        card.append(heading, meta);
        view.body.append(card);
        let preview;
        try {
            preview = await fetchJSON('/api/downloads/direct/preview', {
                method: 'POST', body: directDownloadForm(source), signal: controller.signal,
            });
            if (!alive()) return;
        } catch (error) {
            if (!alive()) return;
            meta.textContent = error?.message || '无法解析，请确认种子或链接完整';
            card.classList.add('is-error');
            return;
        }
        heading.textContent = String(preview.title || heading.textContent);
        meta.textContent = preview.kind === 'torrent'
            ? `种子 · ${preview.file_count || 0} 个文件 · ${formatBytes(preview.total_size)}`
            : '磁力链接';
        const group = element('div', 'agent-download-targets');
        group.setAttribute('role', 'radiogroup');
        group.setAttribute('aria-label', '下载目标');
        const name = `agent-download-target-${++downloadCardCount}`;
        let targets = [];
        let radios = [];
        const chosen = () => targets[Number(radios.find(input => input.checked)?.value)];
        const submit = element('button', 'agent-download-submit', '提交下载');
        submit.type = 'button';
        const cancel = element('button', 'agent-download-cancel', '取消');
        cancel.type = 'button';
        const review = element('a', 'jump-btn', '查看下载记录');
        review.href = '/downloads?view=issues';
        review.hidden = true;
        const actions = element('div', 'agent-download-actions');
        actions.append(submit, cancel, review);
        card.append(group, actions);
        function renderTargets(nextTargets) {
            const previous = chosen();
            targets = Array.isArray(nextTargets) ? nextTargets : [];
            group.replaceChildren();
            radios = targets.map((option, index) => {
                const label = element('label', 'agent-download-option');
                if (option.target === 'both' || 'nsfw_source_id' in option) label.classList.add('is-wide');
                const input = element('input');
                input.type = 'radio';
                input.name = name;
                input.value = String(index);
                input.disabled = !option.ready;
                label.append(input, element('span', 'agent-download-option-label', String(option.label || option.target)));
                if (!option.ready) label.append(element('small', 'agent-download-option-note', option.nsfw_source_id === '' ? '未配置' : '未就绪'));
                group.append(label);
                return input;
            });
            const selected = radios.find((input, index) => !input.disabled && targets[index].target === previous?.target
                && targets[index].nsfw_source_id === previous.nsfw_source_id) || radios.find(input => !input.disabled);
            if (selected) selected.checked = true;
            submit.disabled = !selected;
        }
        renderTargets(preview.targets);
        const setChoicesDisabled = disabled => radios.forEach((input, index) => { input.disabled = disabled || !targets[index].ready; });
        const selectFiles = source.file ? element('button', 'agent-download-cancel', '用 Agent 选文件')
            : magnetDialog ? element('button', 'agent-download-cancel', '选择文件') : null;
        if (selectFiles) {
            selectFiles.type = 'button';
            actions.insertBefore(selectFiles, cancel);
        }
        if (source.url && selectFiles) {
            selectFiles.addEventListener('click', () => magnetDialog.open(selectFiles, {
                text: source.url, start: true, preferred: chosen(), onSubmit: () => dismissDownloadCard(view.item),
            }));
        }
        if (source.file && selectFiles) {
            const summary = meta.textContent;
            let savedTorrent = null;
            selectFiles.addEventListener('click', async () => {
                submit.disabled = selectFiles.disabled = cancel.disabled = true;
                setChoicesDisabled(true);
                card.classList.remove('is-error');
                meta.textContent = '正在添加种子…';
                try {
                    if (!savedTorrent) {
                        rememberSession(sessionId);
                        const {file} = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(sessionId)}/torrent`, {
                            method: 'POST', body: source.file, signal: controller.signal,
                            headers: {'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(source.file.name)},
                        });
                        if (!alive()) return;
                        if (!file?.id || !file.name) throw new Error('未收到种子添加结果，请重试。');
                        savedTorrent = file;
                    }
                    const draft = `请列出种子「${savedTorrent.name}」（种子编号 ${savedTorrent.id}）在光鸭可选的文件。`;
                    fillDraft(draft);
                    if (promptInput.value === draft) dismissDownloadCard(view.item);
                    else meta.textContent = summary;
                } catch (error) {
                    if (!alive()) return;
                    meta.textContent = `未能添加种子。${error.message}`;
                    card.classList.add('is-error');
                } finally {
                    if (alive()) {
                        setChoicesDisabled(false);
                        submit.disabled = !chosen();
                        selectFiles.disabled = cancel.disabled = false;
                    }
                }
            });
        }
        const showRecovery = (retryable) => {
            group.hidden = submit.hidden = !retryable;
            submit.disabled = !retryable;
            setChoicesDisabled(!retryable);
            submit.textContent = '重试提交';
            cancel.disabled = false;
            cancel.textContent = retryable ? '取消' : '关闭';
            review.hidden = false;
            card.classList.add('is-error');
        };
        cancel.addEventListener('click', () => dismissDownloadCard(view.item));
        submit.addEventListener('click', async (event) => {
            if (submit.disabled || event.detail > 1 || !alive()) return;
            const option = chosen();
            if (!option) return;
            if (selectFiles) selectFiles.hidden = true;
            submit.disabled = cancel.disabled = true;
            setChoicesDisabled(true);
            submit.textContent = '正在提交…';
            card.classList.remove('is-error');
            try {
                const result = await fetchJSON('/api/downloads/direct/submit', {method: 'POST', body: directDownloadForm(source, option)});
                if (!alive()) return;
                const status = String(result.status || 'manual_review');
                const submitted = status === 'submitted' && result.ok === true;
                const duplicate = status === 'duplicate' && result.duplicate === true;
                const requestId = Number.isSafeInteger(result.request_id) && result.request_id > 0 ? result.request_id : null;
                const requestLabel = requestId ? `下载请求 #${requestId}` : '下载请求';
                const cloudLabel = option.nsfw_source_id ? option.label
                    : targets.find(item => item.target === 'guangya' && !('nsfw_source_id' in item))?.label;
                const succeeded = (result.succeeded || [])
                    .filter(target => target === 'qb' || target === 'guangya')
                    .map(target => target === 'qb' ? 'qBittorrent' : (duplicate ? '光鸭云盘' : cloudLabel || '光鸭云盘'));
                let receiptSummary = '';
                if (requestId) {
                    if (submitted) receiptSummary = `${requestLabel} 已提交`;
                    else if (duplicate) receiptSummary = `已有${requestLabel}`;
                    else if (status === 'partial' && succeeded.length) receiptSummary = `${requestLabel} 仅部分目标已提交`;
                }
                const summary = receiptSummary || result.summary || `${requestLabel} 受理结果待核对`;
                const targetSummary = succeeded.length ? `${duplicate ? '原请求已提交' : '已提交'}：${succeeded.join('、')}` : '';
                meta.textContent = [summary, targetSummary, result.error].filter(Boolean).join(' · ');
                if (submitted) {
                    group.remove();
                    actions.replaceChildren();
                    card.classList.add('is-done');
                } else {
                    review.href = status === 'duplicate' ? '/downloads' : '/downloads?view=issues';
                    showRecovery(status === 'failed' && result.ok === false && !succeeded.length);
                }
                if (receiptSummary) {
                    lifecycle.receipt = {requestId, order: ++downloadReceiptOrder};
                    const reply = element('button', 'agent-download-cancel', '引用回执');
                    reply.type = 'button';
                    reply.dataset.replyMessage = '';
                    view.item.dataset.downloadReceipt = clipText(
                        `${DOWNLOAD_RECEIPT_PREFIX}${meta.textContent}\n资源：${result.title || heading.textContent}\n当前进度请按请求号核对。`, REPLY_LIMIT,
                    );
                    actions.append(reply);
                } else if (submitted) actions.remove();
            } catch (error) {
                if (!alive()) return;
                const notSubmitted = error?.status === 400 && error?.payload?.code === 'download_not_submitted';
                if (notSubmitted && Array.isArray(error.payload.targets)) {
                    renderTargets(error.payload.targets);
                    meta.textContent = error.message;
                    submit.textContent = '提交下载';
                    cancel.disabled = false;
                    return;
                }
                meta.textContent = notSubmitted ? `本次未提交：${error.message}。可修改目标或返回重新选择资源。`
                    : `提交状态未知，请先在下载页核对，勿重复提交。${error?.message || ''}`;
                showRecovery(notSubmitted);
            }
        });
        scrollToBottom(true);
    }

    function setReply(text, candidateRef = '') {
        replyDraft = String(text || '').trim().slice(0, REPLY_LIMIT);
        replyCandidateRef = replyDraft ? candidateRef : '';
        if (replyText) replyText.textContent = clipText(replyDraft.replace(/\s+/g, ' '), 160);
        if (replyBar) replyBar.hidden = !replyDraft;
        syncSend();
        syncViewportHeight();
        if (replyDraft) promptInput?.focus();
    }

    function appendText(parent, value) {
        const text = String(value || '');
        if (!text) return;
        const previous = parent.lastChild;
        if (previous?.nodeType === 3) previous.nodeValue += text;
        else parent.append(document.createTextNode(text));
    }

    function safeMarkdownLink(rawHref) {
        const value = String(rawHref || '').trim();
        if (!value) return null;
        if (value.startsWith('#') || (value.startsWith('/') && !value.startsWith('//')) || value.startsWith('?')) {
            return {href: value, external: false};
        }
        try {
            const parsed = new URL(value, window.location.href);
            const protocol = parsed.protocol.toLowerCase();
            if (!['http:', 'https:', 'mailto:'].includes(protocol)) return null;
            return {
                href: parsed.href,
                external: protocol === 'mailto:' || parsed.origin !== window.location.origin,
            };
        } catch (_) {
            return null;
        }
    }

    function trimBareUrl(value) {
        let url = String(value || '');
        while (/[.,;:!?，。；：！？》】）}]$/.test(url)) url = url.slice(0, -1);
        return url;
    }

    function appendMarkdownLink(parent, label, rawHref, depth) {
        const target = safeMarkdownLink(rawHref);
        if (!target) {
            appendInlineMarkdown(parent, label, depth + 1);
            return;
        }
        const anchor = element('a', 'agent-md-link');
        anchor.href = target.href;
        if (target.external) {
            anchor.target = '_blank';
            anchor.rel = 'noopener noreferrer';
        }
        if (/^(?:https?:\/\/|mailto:)/i.test(label)) appendText(anchor, label);
        else appendInlineMarkdown(anchor, label, depth + 1);
        parent.append(anchor);
    }

    function markdownLinkAt(source, start) {
        const image = source.startsWith('![', start);
        const labelStart = start + (image ? 2 : 1);
        const labelEnd = source.indexOf('](', labelStart);
        if (labelEnd < 0) return null;
        let cursor = labelEnd + 2;
        let nesting = 0;
        let escaped = false;
        for (; cursor < source.length; cursor += 1) {
            const character = source[cursor];
            if (escaped) {
                escaped = false;
                continue;
            }
            if (character === '\\') {
                escaped = true;
                continue;
            }
            if (character === '(') nesting += 1;
            if (character === ')' && nesting > 0) nesting -= 1;
            else if (character === ')' && nesting === 0) break;
        }
        if (cursor >= source.length) return null;
        const destination = source.slice(labelEnd + 2, cursor).trim();
        const match = destination.match(/^(?:<([^>]+)>|([^\s]+))(?:\s+["'].*["'])?$/);
        if (!match) return null;
        return {
            image,
            label: source.slice(labelStart, labelEnd),
            href: match[1] || match[2] || '',
            end: cursor + 1,
        };
    }

    function appendInlineMarkdown(parent, input, depth = 0) {
        const source = String(input || '');
        if (!source || depth > MAX_MARKDOWN_DEPTH) {
            appendText(parent, source);
            return;
        }
        let index = 0;
        while (index < source.length) {
            const escapedCharacter = source[index + 1] || '';
            if (source[index] === '\\' && '\\`*{}[]()#+-.!_|>~'.includes(escapedCharacter)) {
                appendText(parent, source[index + 1]);
                index += 2;
                continue;
            }

            if (source[index] === '`') {
                const marker = source.slice(index).match(/^`+/)?.[0] || '`';
                const end = source.indexOf(marker, index + marker.length);
                if (end >= 0) {
                    const code = element('code', 'agent-md-inline-code', source.slice(index + marker.length, end).replace(/^ | $/g, ''));
                    parent.append(code);
                    index = end + marker.length;
                    continue;
                }
            }

            if (source.startsWith('![', index) || source[index] === '[') {
                const link = markdownLinkAt(source, index);
                if (link) {
                    if (link.image) {
                        const alt = element('span', 'agent-md-image-alt');
                        alt.setAttribute('role', 'img');
                        alt.setAttribute('aria-label', link.label || '图片');
                        alt.append(icon('image'), element('span', '', link.label || '图片'));
                        parent.append(alt);
                    } else {
                        appendMarkdownLink(parent, link.label, link.href, depth);
                    }
                    index = link.end;
                    continue;
                }
            }

            const strongMarker = source.startsWith('**', index) ? '**' : source.startsWith('__', index) ? '__' : '';
            if (strongMarker) {
                const end = source.indexOf(strongMarker, index + 2);
                if (end > index + 2) {
                    const strong = document.createElement('strong');
                    appendInlineMarkdown(strong, source.slice(index + 2, end), depth + 1);
                    parent.append(strong);
                    index = end + 2;
                    continue;
                }
            }

            if (source.startsWith('~~', index)) {
                const end = source.indexOf('~~', index + 2);
                if (end > index + 2) {
                    const deleted = document.createElement('del');
                    appendInlineMarkdown(deleted, source.slice(index + 2, end), depth + 1);
                    parent.append(deleted);
                    index = end + 2;
                    continue;
                }
            }

            const emphasisMarker = source[index] === '*' ? '*' : source[index] === '_' ? '_' : '';
            if (emphasisMarker) {
                const previous = source[index - 1] || '';
                const next = source[index + 1] || '';
                const canOpen = next && !/\s/.test(next) && !(emphasisMarker === '_' && /[\p{L}\p{N}]/u.test(previous));
                const end = canOpen ? source.indexOf(emphasisMarker, index + 1) : -1;
                if (end > index + 1) {
                    const emphasis = document.createElement('em');
                    appendInlineMarkdown(emphasis, source.slice(index + 1, end), depth + 1);
                    parent.append(emphasis);
                    index = end + 1;
                    continue;
                }
            }

            if (source[index] === '<') {
                const autoLink = source.slice(index).match(/^<(https?:\/\/[^>]+|mailto:[^>]+)>/i);
                if (autoLink) {
                    appendMarkdownLink(parent, autoLink[1], autoLink[1], depth);
                    index += autoLink[0].length;
                    continue;
                }
            }

            const beginsBareLink = source.startsWith('http://', index) || source.startsWith('https://', index);
            const bareLink = beginsBareLink ? source.slice(index).match(/^https?:\/\/[^\s<]+/i) : null;
            if (bareLink) {
                const href = trimBareUrl(bareLink[0]);
                appendMarkdownLink(parent, href, href, depth);
                index += href.length;
                continue;
            }

            let next = index + 1;
            while (next < source.length) {
                const character = source[next];
                if ('\\`*_[~<'.includes(character)
                    || character === '['
                    || (character === '!' && source[next + 1] === '[')
                    || source.startsWith('http://', next)
                    || source.startsWith('https://', next)) break;
                next += 1;
            }
            appendText(parent, source.slice(index, next));
            index = next;
        }
    }

    function splitMarkdownTableRow(value) {
        let line = String(value || '').trim();
        if (line.startsWith('|')) line = line.slice(1);
        if (line.endsWith('|')) line = line.slice(0, -1);
        const cells = [];
        let current = '';
        let codeMarker = false;
        for (let index = 0; index < line.length; index += 1) {
            const character = line[index];
            const next = line[index + 1] || '';
            if (character === '\\' && ['|', '\\', '`'].includes(next)) {
                current += next;
                index += 1;
                continue;
            }
            if (character === '`') codeMarker = !codeMarker;
            if (character === '|' && !codeMarker) {
                cells.push(current.trim());
                current = '';
            } else {
                current += character;
            }
        }
        cells.push(current.trim());
        return cells;
    }

    function markdownTableDefinition(lines, index) {
        if (index + 1 >= lines.length || !lines[index].includes('|')) return null;
        const header = splitMarkdownTableRow(lines[index]);
        const separators = splitMarkdownTableRow(lines[index + 1]);
        if (header.length < 2 || header.length !== separators.length) return null;
        if (!separators.every((cell) => /^:?-{3,}:?$/.test(cell.replace(/\s/g, '')))) return null;
        return {header, separators};
    }

    function markdownListItem(value) {
        const unordered = String(value || '').match(/^\s{0,3}[-+*•]\s+(.+)$/);
        if (unordered) return {ordered: false, value: unordered[1], start: 1};
        const ordered = String(value || '').match(/^\s{0,3}(\d{1,4})[.)、]\s+(.+)$/);
        return ordered ? {ordered: true, value: ordered[2], start: Number(ordered[1]) || 1} : null;
    }

    function isMarkdownBlockStart(lines, index) {
        const line = String(lines[index] || '');
        return /^\s{0,3}(?:`{3,}|~{3,})/.test(line)
            || /^\s{0,3}#{1,6}\s+/.test(line)
            || /^\s{0,3}>/.test(line)
            || /^\s{0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/.test(line)
            || Boolean(markdownListItem(line))
            || Boolean(markdownTableDefinition(lines, index));
    }

    function appendMarkdownBlocks(root, input, depth = 0) {
        const lines = String(input || '').replace(/\r\n?/g, '\n').split('\n');
        let index = 0;
        while (index < lines.length) {
            const raw = lines[index];
            const line = raw.trim();
            if (!line) {
                index += 1;
                continue;
            }

            const fence = raw.match(/^\s{0,3}(`{3,}|~{3,})\s*([^\s`]*)\s*$/);
            if (fence) {
                const marker = fence[1];
                const language = String(fence[2] || '').replace(/[^A-Za-z0-9_+.-]/g, '').slice(0, 24);
                const values = [];
                index += 1;
                while (index < lines.length && !new RegExp(`^\\s{0,3}${marker[0]}{${marker.length},}\\s*$`).test(lines[index])) {
                    values.push(lines[index]);
                    index += 1;
                }
                if (index < lines.length) index += 1;
                const frame = element('div', 'agent-md-code-frame');
                if (language) frame.append(element('span', 'agent-md-code-language', language));
                const pre = document.createElement('pre');
                pre.append(element('code', '', values.join('\n')));
                frame.append(pre);
                root.append(frame);
                continue;
            }

            const heading = raw.match(/^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/);
            if (heading) {
                const level = heading[1].length;
                const title = element(`h${Math.min(6, level + 1)}`, `agent-md-heading agent-md-heading-${level}`);
                appendInlineMarkdown(title, heading[2]);
                root.append(title);
                index += 1;
                continue;
            }

            if (/^\s{0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/.test(raw)) {
                root.append(document.createElement('hr'));
                index += 1;
                continue;
            }

            if (/^\s{0,3}>/.test(raw)) {
                const quoteLines = [];
                while (index < lines.length && /^\s{0,3}>/.test(lines[index])) {
                    quoteLines.push(lines[index].replace(/^\s{0,3}>\s?/, ''));
                    index += 1;
                }
                const quote = document.createElement('blockquote');
                if (depth < MAX_MARKDOWN_DEPTH) appendMarkdownBlocks(quote, quoteLines.join('\n'), depth + 1);
                else appendText(quote, quoteLines.join('\n'));
                root.append(quote);
                continue;
            }

            const table = markdownTableDefinition(lines, index);
            if (table) {
                const scroll = element('div', 'agent-md-table-scroll');
                scroll.tabIndex = 0;
                scroll.setAttribute('role', 'region');
                scroll.setAttribute('aria-label', 'Markdown 表格');
                const tableNode = document.createElement('table');
                const head = document.createElement('thead');
                const headRow = document.createElement('tr');
                table.header.forEach((value, cellIndex) => {
                    const cell = document.createElement('th');
                    const separator = table.separators[cellIndex].replace(/\s/g, '');
                    if (separator.startsWith(':') && separator.endsWith(':')) cell.className = 'is-center';
                    else if (separator.endsWith(':')) cell.className = 'is-right';
                    appendInlineMarkdown(cell, value);
                    headRow.append(cell);
                });
                head.append(headRow);
                tableNode.append(head);
                const body = document.createElement('tbody');
                index += 2;
                while (index < lines.length && lines[index].trim() && lines[index].includes('|')) {
                    const values = splitMarkdownTableRow(lines[index]);
                    const row = document.createElement('tr');
                    table.header.forEach((_, cellIndex) => {
                        const cell = document.createElement('td');
                        const separator = table.separators[cellIndex].replace(/\s/g, '');
                        if (separator.startsWith(':') && separator.endsWith(':')) cell.className = 'is-center';
                        else if (separator.endsWith(':')) cell.className = 'is-right';
                        appendInlineMarkdown(cell, values[cellIndex] || '');
                        row.append(cell);
                    });
                    body.append(row);
                    index += 1;
                }
                tableNode.append(body);
                scroll.append(tableNode);
                root.append(scroll);
                continue;
            }

            const listItem = markdownListItem(raw);
            if (listItem) {
                const list = document.createElement(listItem.ordered ? 'ol' : 'ul');
                if (listItem.ordered && listItem.start !== 1) list.start = listItem.start;
                while (index < lines.length) {
                    const item = markdownListItem(lines[index]);
                    if (!item || item.ordered !== listItem.ordered) break;
                    const row = document.createElement('li');
                    const task = item.value.match(/^\[([ xX])\]\s+(.+)$/);
                    if (task) {
                        row.className = 'agent-md-task';
                        const marker = element('span', 'agent-md-task-marker', task[1].toLowerCase() === 'x' ? '✓' : '');
                        marker.setAttribute('aria-hidden', 'true');
                        row.append(marker);
                        appendInlineMarkdown(row, task[2]);
                    } else {
                        appendInlineMarkdown(row, item.value);
                    }
                    list.append(row);
                    index += 1;
                }
                root.append(list);
                continue;
            }

            const paragraphLines = [];
            while (index < lines.length && lines[index].trim() && (paragraphLines.length === 0 || !isMarkdownBlockStart(lines, index))) {
                paragraphLines.push(lines[index]);
                index += 1;
            }
            const paragraphText = paragraphLines.map((value) => value.trim()).join(' ');
            const paragraph = element('p', root.childElementCount === 0 && paragraphText.length <= 140 ? 'agent-answer-lead' : '');
            paragraphLines.forEach((value, lineIndex) => {
                const hardBreak = /\s{2}$/.test(value) || /\\$/.test(value);
                appendInlineMarkdown(paragraph, value.replace(/(?:\s{2}|\\)$/, '').trim());
                if (lineIndex < paragraphLines.length - 1) paragraph.append(hardBreak ? document.createElement('br') : document.createTextNode(' '));
            });
            root.append(paragraph);
        }
    }

    function parseTextBlocks(text) {
        const root = element('div', 'agent-rich-text');
        appendMarkdownBlocks(root, text);
        return root;
    }

    function replaceRichText(target, text) {
        const rendered = parseTextBlocks(text);
        target.classList.add('agent-rich-text');
        target.replaceChildren(...rendered.childNodes);
        if (target.querySelector('[data-lucide]')) renderIcons(target);
    }

    function cancelTurnMarkdownRender(turn) {
        if (!turn) return;
        if (turn.markdownTimer !== null) window.clearTimeout(turn.markdownTimer);
        if (turn.markdownFrame !== null) window.cancelAnimationFrame(turn.markdownFrame);
        turn.markdownTimer = null;
        turn.markdownFrame = null;
    }

    function normalizeStreamingMarkdown(text) {
        const value = String(text || '');
        const lines = value.split('\n');
        const last = lines[lines.length - 1] || '';
        const markers = last.match(/\*\*/g);
        if (markers && markers.length % 2 === 1 && !/\*\*\s*$/.test(last)) {
            lines[lines.length - 1] = `${last.replace(/\*$/, '')}**`;
            return lines.join('\n');
        }
        return value;
    }

    function renderTurnMarkdown(turn, text, {immediate = false} = {}) {
        if (!turn?.text) return;
        turn.pendingMarkdown = String(text || '');
        const commit = () => {
            const shouldFollow = followOutput && transcriptNearBottom();
            turn.markdownTimer = null;
            turn.markdownFrame = null;
            replaceRichText(turn.text, normalizeStreamingMarkdown(turn.pendingMarkdown));
            turn.lastMarkdownRender = performance.now();
            if (shouldFollow) scrollToBottom();
        };
        if (immediate) {
            cancelTurnMarkdownRender(turn);
            commit();
            return;
        }
        if (turn.markdownTimer !== null || turn.markdownFrame !== null) return;
        const delay = Math.max(0, STREAM_MARKDOWN_INTERVAL_MS - (performance.now() - turn.lastMarkdownRender));
        turn.markdownTimer = window.setTimeout(() => {
            turn.markdownTimer = null;
            turn.markdownFrame = window.requestAnimationFrame(commit);
        }, delay);
    }

    function createTurnProcess() {
        const processView = element('div', 'agent-process-view');
        const head = element('div', 'agent-stream-head');
        const headText = element('span', 'agent-stream-label', '正在理解任务');
        const elapsed = element('time', 'agent-stream-elapsed');
        elapsed.hidden = true;
        elapsed.title = '本轮处理耗时';
        const toggle = element('button', 'agent-process-toggle');
        toggle.type = 'button';
        toggle.hidden = true;
        toggle.setAttribute('aria-expanded', 'false');
        toggle.setAttribute('aria-label', '展开处理过程');
        toggle.setAttribute('aria-controls', createId('process'));
        toggle.append(icon('chevron-right'));
        toggle.addEventListener('click', () => setProcessExpanded(processView, toggle.getAttribute('aria-expanded') !== 'true'));
        head.append(icon('loader-circle'), headText, elapsed, toggle);
        processView.append(head);
        return {processView, head, headText, elapsed, toggle};
    }

    function setProcessExpanded(view, expanded) {
        const process = view.querySelector('.agent-process');
        const toggle = view.querySelector('.agent-process-toggle');
        if (!process || !toggle) return;
        process.hidden = !expanded;
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.setAttribute('aria-label', expanded ? '收起处理过程' : '展开处理过程');
    }

    function setReasoningExpanded(toggle, expanded) {
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.textContent = expanded ? '收起摘要' : '展开摘要';
        toggle.closest('.agent-process-item').querySelector('.agent-activity-summary').hidden = !expanded;
    }

    function updateTurnActivity(turn, activity) {
        if (!activity || typeof activity.id !== 'string' || !activity.id.trim()) return;
        const reasoning = activity.kind === 'reasoning';
        const statuses = {running: '处理中', success: '已完成', partial: '部分完成', failed: '失败',
            approval_required: '等待确认', cancelled: '已取消'};
        if (reasoning ? typeof activity.text !== 'string' || !activity.text.trim()
            : activity.kind !== 'tool' || !Object.hasOwn(statuses, activity.status)
                || typeof activity.label !== 'string' || !activity.label.trim()) return;
        turn.activities ||= new Map();
        if (!turn.processView) {
            Object.assign(turn, createTurnProcess());
            turn.card.before(turn.processView);
            renderIcons(turn.head);
        }
        turn.processView.hidden = false;
        let process = turn.processView.querySelector('.agent-process');
        if (!process) {
            process = element('div', 'agent-process');
            process.id = turn.toggle.getAttribute('aria-controls');
            process.hidden = true;
            process.tabIndex = 0;
            process.setAttribute('role', 'region');
            process.setAttribute('aria-label', '处理过程');
            process.append(element('ol', 'agent-process-list'));
            turn.processView.append(process);
        }
        const key = `${activity.kind}:${activity.id}`;
        let record = turn.activities.get(key);
        if (!record) {
            const node = element('li', 'agent-process-item');
            node.dataset.activityKey = key;
            node.dataset.kind = activity.kind;
            const heading = element('div', 'agent-activity-heading');
            const label = element('strong', 'agent-activity-label');
            const status = element('span', 'agent-activity-status');
            const summary = element('p', 'agent-activity-summary');
            heading.append(label, status);
            node.append(heading, summary);
            const reasoningToggle = reasoning ? element('button', 'agent-reasoning-toggle') : null;
            if (reasoningToggle) {
                summary.id = createId('reasoning');
                reasoningToggle.type = 'button';
                reasoningToggle.setAttribute('aria-controls', summary.id);
                reasoningToggle.addEventListener('click', () => setReasoningExpanded(
                    reasoningToggle, reasoningToggle.getAttribute('aria-expanded') !== 'true',
                ));
                heading.append(reasoningToggle);
            }
            record = {node, label, status, summary, reasoningToggle, text: ''};
            turn.activities.set(key, record);
            process.firstElementChild.append(node);
            if (turn.activities.size > MAX_TURN_ACTIVITIES) {
                const oldest = turn.activities.keys().next().value;
                turn.activities.get(oldest).node.remove();
                turn.activities.delete(oldest);
            }
        }
        const text = reasoning ? clipText(activity.text, MAX_REASONING_TEXT)
            : typeof activity.summary === 'string' ? activity.summary : '';
        const label = reasoning ? '思考摘要' : activity.label;
        const status = reasoning ? '' : statuses[activity.status];
        if (record.label.textContent !== label) record.label.textContent = label;
        if (record.status.textContent !== status) record.status.textContent = status;
        if (record.text !== text) record.summary.textContent = text;
        record.text = text;
        record.status.hidden = reasoning;
        record.summary.hidden = !text;
        if (record.reasoningToggle) {
            const shortened = text.length > 360 || text.split('\n', 6).length > 5;
            record.reasoningToggle.hidden = !shortened;
            if (shortened) setReasoningExpanded(record.reasoningToggle, record.reasoningToggle.getAttribute('aria-expanded') === 'true');
        }
        record.node.dataset.status = reasoning ? '' : activity.status;
        turn.toggle.hidden = false;
    }

    function createStreamingCard(turn = null) {
        const card = element('section', 'agent-result-card agent-reply agent-streaming');
        const process = turn?.processView ? {
            processView: turn.processView, head: turn.head, headText: turn.headText,
            elapsed: turn.elapsed, toggle: turn.toggle,
        } : createTurnProcess();
        process.processView.hidden = false;
        const text = element('div', 'agent-stream-text agent-rich-text');
        card.append(process.processView, text);
        return {
            card,
            ...process,
            text,
        };
    }

    function settleTurnActivities(turn) {
        turn?.activities?.forEach(record => {
            if (record.node.dataset.status !== 'running') return;
            record.status.textContent = '结果待核对';
            record.node.dataset.status = 'unconfirmed';
        });
    }

    function createAssistantTurn({recovered = false, scroll = true, before = null} = {}) {
        const view = appendMessage('assistant', {recovered, scroll, before});
        const stream = createStreamingCard();
        view.body.append(stream.card);
        renderIcons(stream.card);
        return {
            ...view,
            ...stream,
            startedAt: recovered ? null : Date.now(),
            finishedAt: null,
            rounds: new Map(),
            currentRound: 0,
            effectReceipts: new Map(),
            completedPlanIds: new Set(),
            approvalNode: null,
            pendingMarkdown: '',
            markdownTimer: null,
            markdownFrame: null,
            lastMarkdownRender: 0,
        };
    }

    function updateTurnElapsed(turn) {
        if (!turn?.elapsed || !Number.isFinite(turn.startedAt)) return;
        const seconds = Math.max(0, Math.floor(((turn.finishedAt ?? Date.now()) - turn.startedAt) / 1000));
        turn.elapsed.hidden = false;
        turn.elapsed.dateTime = `PT${seconds}S`;
        turn.elapsed.textContent = `· ${seconds}秒`;
    }

    function setTurnStatus(turn, label, iconName = 'loader-circle') {
        if (!turn?.head) return;
        // 阶段切换先提交已收到的正文；正文不能依赖可能暂停的动画帧才追上状态。
        if (turn.markdownTimer !== null || turn.markdownFrame !== null) {
            renderTurnMarkdown(turn, turn.pendingMarkdown, {immediate: true});
        }
        turn.headText.textContent = label;
        const currentIcon = turn.head.firstElementChild;
        if (currentIcon?.getAttribute('data-lucide') !== iconName) {
            currentIcon?.replaceWith(icon(iconName));
            renderIcons(turn.head);
        }
        updateTurnElapsed(turn);
    }

    function publicSummary(value) {
        if (value && typeof value === 'object') {
            for (const key of ['summary', 'message', 'title', 'status']) {
                if (typeof value[key] === 'string' && value[key].trim()) return value[key].trim();
            }
        }
        return typeof value === 'string' ? value.trim() : '';
    }

    function finalizeAnswer(turn, text) {
        settleTurnActivities(turn);
        turn.failed = false;
        turn.followupFailed = false;
        turn.finishedAt ??= Date.now();
        cancelTurnMarkdownRender(turn);
        promoteTurnCard(turn);
        const answer = typeof text === 'string' ? text : '';
        if (!answer.trim() && turn.candidateGroup) {
            if (!turn.activities?.size) turn.processView?.remove();
            else setTurnStatus(turn, '本轮已结束', 'check');
            turn.text?.remove();
            scrollToBottom();
            return;
        }
        if (!answer.trim() && turn.effectReceipts?.size) {
            finalizeError(turn, '服务端未提供最终答复；请以执行回执核对状态。');
            return;
        }
        if (!answer.trim() && !turn.activities?.size) {
            turn.item?.remove();
            setConsoleEmpty(!transcript?.childElementCount);
            return;
        }
        turn.card.classList.remove('agent-streaming', 'is-interrupted');
        turn.card.classList.add('has-narrative', 'is-conversation');
        turn.item?.classList.remove('is-confirmation');
        if (Number.isFinite(turn.startedAt)) {
            const waiting = turn.waiting || [...turn.effectReceipts.values()].some(record => record.followupPending);
            const label = waiting ? '等待后台结果' : ({success: '已完成', effect_completed: '已完成',
                partial: '部分完成', failed: '未能完成'}[turn.completionStatus] || '本轮已结束');
            setTurnStatus(turn, label, waiting ? 'clock-3' : ['partial', 'failed'].includes(turn.completionStatus) ? 'triangle-alert' : 'check');
        } else if (turn.activities?.size) setTurnStatus(turn, '处理过程', 'list-checks');
        else turn.processView.remove();
        turn.text.className = 'agent-narrative agent-rich-text';
        replaceRichText(turn.text, answer);
        if (turn.candidateGroup && !turn.card.querySelector('.agent-result-downloads')) {
            const link = element('a', 'agent-result-downloads', '查看下载任务');
            link.href = '/downloads';
            turn.card.append(link);
            syncCandidateButtons();
        }
        scrollToBottom();
    }

    function finalizeError(turn, message, {cancelled = false} = {}) {
        settleTurnActivities(turn);
        turn.failed = true;
        turn.cancelled = cancelled;
        turn.finishedAt ??= Date.now();
        cancelTurnMarkdownRender(turn);
        const trustedReceipt = trustedEffectReceipt(turn);
        const protectedWriteStop = cancelled && turn.confirmationRequested === true;
        const finalMessage = protectedWriteStop
            ? CONFIRMATION_STOP_NOTICE
            : message || (cancelled ? '本轮处理已停止。' : 'Agent 暂时无法完成该请求。');
        promoteTurnCard(turn);
        if (trustedReceipt) {
            turn.followupFailed = true;
            turn.card.classList.remove('agent-streaming', 'is-interrupted', 'agent-cancelled');
            turn.card.classList.add('has-narrative', 'is-conversation');
            turn.card.classList.toggle('is-interrupted', Boolean(turn.effectError));
            turn.item?.classList.remove('is-confirmation');
            setTurnStatus(turn, '已保留服务端回执，后续状态需核对', 'triangle-alert');
            turn.text.className = 'agent-narrative agent-rich-text';
            replaceRichText(
                turn.text,
                turn.effectError && [...turn.effectReceipts.values()].every(value => value.receipt)
                    ? trustedReceipt : `${trustedReceipt}\n\n⚠️ 后续流程未完成：${finalMessage}`,
            );
            scrollToBottom();
            return;
        }
        turn.card.classList.remove('agent-streaming');
        turn.card.classList.add(protectedWriteStop ? 'is-interrupted' : cancelled ? 'agent-cancelled' : 'is-interrupted');
        setTurnStatus(
            turn,
            protectedWriteStop ? '已停止等待，状态待核对' : cancelled ? '已停止' : '未能完成',
            protectedWriteStop ? 'triangle-alert' : cancelled ? 'circle-stop' : 'triangle-alert',
        );
        turn.text.textContent = finalMessage;
        if (turn.requestMessage && !turn.boundSelection && !turn.card.querySelector('.agent-retry-draft')) {
            const actions = element('div', 'agent-retry-actions');
            const retry = element('button', 'agent-retry-draft', '放回输入框修改');
            retry.type = 'button';
            retry.dataset.agentDraft = turn.requestMessage;
            retry.dataset.agentReplyTo = turn.requestReplyTo || '';
            retry.dataset.agentReplyCandidateRef = turn.requestReplyCandidateRef || '';
            actions.append(retry);
            turn.card.append(actions);
        }
        scrollToBottom();
    }

    function approvalTargetLabel(value) {
        const target = String(value || '').trim().toLowerCase();
        return ({guangya: '光鸭云盘', qb: 'qBittorrent', qbittorrent: 'qBittorrent', both: 'qBittorrent ＋ 光鸭'})[target] || target;
    }

    function scalarPreviewRows(data, confirmation = {}) {
        if (!data || typeof data !== 'object' || Array.isArray(data)) return [];
        const rows = [];
        const object = String(confirmation.object || '').trim();
        if (object) rows.push(['操作对象', object.slice(0, 320)]);
        const target = approvalTargetLabel(data.target);
        if (target) rows.push(['目标', target.slice(0, 80)]);
        const count = Number.isInteger(data.count) ? data.count : Number.isInteger(data.total) ? data.total : null;
        if (count !== null) rows.push(['数量', `${count} 项`]);
        for (const folder of (Array.isArray(data.receiving_folders) ? data.receiving_folders : []).slice(0, 3)) rows.push(['接收目录', String(folder)]);
        for (const [key, label] of [['selected', '已选择'], ['review_required', '待复核']]) {
            if (Number.isInteger(data[key])) rows.push([label, `${data[key]} 项`]);
        }
        return rows.slice(0, 6);
    }

    function approvalListItem(value) {
        if (typeof value === 'string') return value.trim();
        if (!value || typeof value !== 'object') return '';
        for (const key of ['title', 'summary', 'action', 'description', 'name']) {
            if (typeof value[key] === 'string' && value[key].trim()) return value[key].trim();
        }
        return '';
    }

    function buildApprovalScope(data) {
        if (!data || typeof data !== 'object') return null;
        const samples = Array.isArray(data.sample_changes) ? data.sample_changes : [];
        const resources = Array.isArray(data.resources) ? data.resources : data.resource ? [data.resource] : samples;
        const effects = Array.isArray(data.effects) ? data.effects : [];
        if (!resources.length && !effects.length) return null;
        const scope = element('div', 'agent-confirmation-scope');
        if (resources.length) {
            scope.append(element('h4', '', '将处理'));
            const list = element('ul', 'agent-confirmation-list');
            const remaining = element('ul', 'agent-confirmation-list');
            for (const item of resources) {
                if (!item || !['object', 'string'].includes(typeof item)) continue;
                const title = approvalListItem(item) || '未命名资源';
                const site = [item.site_name, item.size_text].filter(Boolean).join(' · ').trim();
                const position = Number.isInteger(item.position) ? `#${item.position} · ` : '';
                const destination = list.childElementCount < 8 ? list : remaining;
                destination.append(element('li', '', `${position}${title}${site ? ` · ${site}` : ''}`));
            }
            // 服务端只回传前几条变更样例；其余条数必须说明，避免误以为卡片已列全。
            const unlisted = resources === samples && Number.isInteger(data.total) ? data.total - samples.length : 0;
            if (unlisted > 0) list.append(element('li', 'is-muted', `其余 ${unlisted} 项未逐条列出`));
            if (list.childElementCount) scope.append(list);
            if (remaining.childElementCount) {
                const more = element('details', 'agent-confirmation-editor');
                more.append(element('summary', '', `另有 ${remaining.childElementCount} 项，展开核对`), remaining);
                scope.append(more);
            }
        }
        if (effects.length) {
            scope.append(element('h4', '', '执行内容'));
            const list = element('ul', 'agent-confirmation-list');
            for (const item of effects.slice(0, 5)) {
                const text = approvalListItem(item);
                if (text) list.append(element('li', '', text));
            }
            if (list.childElementCount) scope.append(list);
        }
        return scope.childElementCount ? scope : null;
    }

    const unconfirmedEffectMessage = '执行结果尚未确认，请先查询实际业务状态，勿直接重复提交。';

    function rememberEffectReceipt(turn, planId, payload) {
        if (!turn || !planId) return;
        if (!(turn.effectReceipts instanceof Map)) turn.effectReceipts = new Map();
        const previous = turn.effectReceipts.get(planId) || {};
        const receipt = typeof payload.receipt === 'string' && payload.receipt.trim()
            ? payload.receipt : previous.receipt || '';
        const summary = publicSummary(payload.result)
            || String(payload.message || '').trim()
            || previous.summary || '';
        const record = {
            receipt, summary,
            followupPending: payload.result?.data?.background_job?.followup_pending === true,
        };
        turn.effectReceipts.set(planId, record);
        return record;
    }

    function trustedEffectReceipt(turn, planId = null) {
        const records = planId === null
            ? [...(turn?.effectReceipts?.values() || [])]
            : [turn?.effectReceipts?.get(planId)].filter(Boolean);
        return records.map(({receipt, summary}) => {
            if (receipt) return receipt;
            const detail = summary ? `服务端摘要：${summary}` : unconfirmedEffectMessage;
            return `⚠️ 执行状态未知。${detail}`;
        }).join('\n\n');
    }

    function buildConfirmationEditor(approval, card, confirm) {
        const properties = approval.editing?.schema?.properties || {};
        if (!Object.keys(properties).length) return null;
        const original = approval.editing.values || {};
        const details = element('details', 'agent-confirmation-editor');
        details.append(element('summary', '', '修改参数'));
        const form = element('form', 'agent-confirmation-form');
        const feedback = element('p', 'agent-confirmation-feedback', '修改后需重新预检，新卡仍需确认；有效期不延长。');
        feedback.setAttribute('role', 'status');
        const controls = new Map();
        const labels = {enabled: '启用', notify_enabled: '发送通知', name: '名称', title: '标题', label: '标签',
            policy: '设置项', value: '设置值', target: '目标', positions: '选择序号', max_series: '检查上限', interval_hours: '间隔（小时）'};
        for (const [key, schema] of Object.entries(properties)) {
            const label = element('label', 'agent-confirmation-field');
            label.append(element('span', '', schema.title || labels[key] || key));
            const value = original[key];
            const choices = schema.enum || (schema.type === 'boolean' ? [true, false] : null);
            let input;
            if (choices) {
                input = element('select');
                if (!(key in original)) input.append(new Option('保持未设置', ''));
                choices.forEach(choice => input.append(new Option(typeof choice === 'boolean' ? (choice ? '是' : '否') : String(choice), JSON.stringify(choice))));
                input.value = key in original ? JSON.stringify(value) : '';
            } else {
                input = element(schema.type === 'array' || schema.oneOf ? 'textarea' : 'input');
                if (input.tagName === 'INPUT') input.type = ['integer', 'number'].includes(schema.type) ? 'number' : 'text';
                input.value = value === undefined ? '' : input.tagName === 'TEXTAREA' ? JSON.stringify(value) : String(value);
                if (schema.minimum !== undefined) input.min = schema.minimum;
                if (schema.maximum !== undefined) input.max = schema.maximum;
                if (schema.maxLength !== undefined) input.maxLength = schema.maxLength;
                if (schema.minLength !== undefined) input.minLength = schema.minLength;
                if (schema.type === 'integer') input.step = '1';
                if (schema.type === 'number') input.step = 'any';
                if (input.tagName === 'TEXTAREA') label.append(element('small', '', schema.type === 'array' ? '使用 JSON 列表，例如 [1,2]' : '使用 JSON 值，例如 10 或 "默认"'));
            }
            input.dataset.confirmationField = key;
            label.append(input);
            form.append(label);
            controls.set(key, {input, schema, initial: input.value});
        }
        const submit = element('button', 'agent-confirmation-explain', '重新预检');
        submit.type = 'submit';
        const discard = element('button', 'agent-confirmation-cancel', '放弃修改');
        discard.type = 'button';
        form.append(feedback, submit, discard);
        const changed = () => [...controls.values()].some(({input, initial}) => input.value !== initial);
        const reset = () => {
            if (busy || card.classList.contains('is-expired')) return;
            controls.forEach(({input, initial}) => { input.value = initial; });
            card.dataset.confirmationChanged = 'false';
            confirm.disabled = approvalCooling(card);
            card.querySelectorAll('[data-trust-grant]').forEach(button => { button.disabled = false; });
            feedback.textContent = '修改后需重新预检，新卡仍需确认；有效期不延长。';
            details.open = false;
            details.querySelector('summary').focus({preventScroll: true});
        };
        discard.addEventListener('click', reset);
        details.addEventListener('keydown', event => {
            if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); reset(); }
        });
        form.addEventListener('input', () => {
            card.dataset.confirmationChanged = String(changed());
            confirm.disabled = changed() || approvalCooling(card);
            card.querySelectorAll('[data-trust-grant]').forEach(button => { button.disabled = changed(); });
            feedback.textContent = changed() ? '参数已修改，请重新预检后确认。' : '修改后需重新预检，新卡仍需确认；有效期不延长。';
        });
        form.addEventListener('submit', async (event) => {
            event.preventDefault();
            if (busy || !changed()) return;
            const patch = {};
            try {
                for (const [key, {input, schema, initial}] of controls) {
                    if (input.value === initial) continue;
                    if (['integer', 'number'].includes(schema.type) && (!input.value.trim() || !Number.isFinite(Number(input.value)))) throw new Error('invalid number');
                    patch[key] = input.tagName === 'SELECT' || input.tagName === 'TEXTAREA'
                        ? JSON.parse(input.value) : ['integer', 'number'].includes(schema.type) ? Number(input.value) : input.value;
                }
            } catch (_) {
                feedback.textContent = '请输入有效的 JSON 值，原卡尚未变更。';
                return;
            }
            const owner = {sessionId, sessionGeneration: sessionLoadGeneration};
            card.querySelectorAll('button, input, select, textarea').forEach(control => { control.disabled = true; });
            form.setAttribute('aria-busy', 'true');
            setBusy(true, owner);
            feedback.style.minHeight = `${feedback.getBoundingClientRect().height}px`;
            feedback.textContent = '正在重新预检，尚未执行变更。';
            try {
                const payload = await fetchJSON('/api/agent/actions/confirm/edit', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({session_id: owner.sessionId, plan_id: approval.plan_id, arguments: patch, request_id: createId('edit')}),
                });
                if (!isCurrentBusyOwner(owner)) return;
                if (payload.plan) {
                    showApproval(approvalTurnForCard(card), payload.plan);
                    transcript.querySelector(`[data-effect-confirm="${CSS.escape(payload.plan.plan_id)}"]`)?.focus({preventScroll: true});
                } else {
                    card.classList.add('is-expired');
                    feedback.textContent = '预检完成，无需变更。旧卡已失效，未执行写入。';
                }
            } catch (error) {
                if (!isCurrentBusyOwner(owner)) return;
                card.classList.add('is-expired');
                feedback.textContent = error.payload?.old_plan_invalidated
                    ? `修改失败，旧卡已失效，未执行变更。${error.message}`
                    : `修改状态待核对，请刷新会话；不会自动执行。${error.message}`;
            } finally {
                if (isCurrentBusyOwner(owner)) {
                    form.removeAttribute('aria-busy');
                    setBusy(false);
                }
            }
        });
        details.append(form);
        return details;
    }

    function renderScopedTrust(grant) {
        if (scopedTrustExpiryTimer) clearTimeout(scopedTrustExpiryTimer);
        if (!scopedTrustBar) {
            scopedTrustBar = element('div', 'agent-scoped-trust-bar');
            scopedTrustBar.hidden = true;
            composer?.before(scopedTrustBar);
        }
        scopedTrustBar.hidden = !grant?.active;
        if (!grant?.active) return;
        const scopeLabel = `本地探索收藏 · TMDB ${grant.scope?.media_type === 'movie' ? '电影' : '剧集'}`;
        const text = element('span', '', `${scopeLabel} · 剩余 ${grant.remaining} 次 · 至 ${new Date(grant.expires_at * 1000).toLocaleTimeString()}`);
        const revoke = element('button', 'agent-action-btn', '撤销预授权');
        revoke.type = 'button';
        const target = sessionId;
        revoke.addEventListener('click', async () => {
            revoke.disabled = true;
            try {
                await fetchJSON('/api/agent/actions/trust', {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({session_id: target, operation: 'revoke', request_id: createId('revoke')})});
                if (sessionId === target) {
                    renderScopedTrust(null);
                    announce(responseStatus, '本会话预授权已撤销，后续变更需逐次确认。');
                }
            } catch (error) {
                if (sessionId === target) announce(responseStatus, error.message || '撤销状态待核对，请重试。');
            } finally { revoke.disabled = false; }
        });
        scopedTrustBar.replaceChildren(text, revoke);
        scopedTrustExpiryTimer = setTimeout(() => {
            if (sessionId === target) renderScopedTrust(null);
        }, Math.max(0, grant.expires_at * 1000 - Date.now()));
    }

    function buildScopedTrust(approval, card) {
        if (!approval.trust_eligible) return null;
        const details = element('details', 'agent-confirmation-editor');
        details.append(element('summary', '', '限定低风险预授权（默认关闭）'));
        const form = element('form', 'agent-confirmation-form');
        const tool = element('label', 'agent-confirmation-trust-check');
        const toolCheck = element('input');
        toolCheck.type = 'checkbox';
        toolCheck.required = true;
        tool.append(toolCheck, element('span', '', `允许动作：${approval.confirmation?.action || approval.tool_name}`));
        const scope = element('label', 'agent-confirmation-trust-check');
        const scopeCheck = element('input');
        scopeCheck.type = 'checkbox';
        scopeCheck.required = true;
        const scopeLabel = `本地探索收藏 · TMDB ${approval.trust_scope?.media_type === 'movie' ? '电影' : '剧集'}`;
        scope.append(scopeCheck, element('span', '', `范围：仅当前会话，${scopeLabel}，允许添加不同条目`));
        const count = element('label', 'agent-confirmation-field');
        count.append(element('span', '', '最多自动执行次数'));
        const maxActions = element('select');
        maxActions.required = true;
        maxActions.append(new Option('请选择次数上限', ''), new Option('5 次', '5'), new Option('10 次', '10'), new Option('20 次', '20'));
        count.append(maxActions);
        const duration = element('label', 'agent-confirmation-field');
        duration.append(element('span', '', '有效期'));
        const select = element('select');
        select.required = true;
        select.append(new Option('请选择有效期', ''), new Option('5 分钟', '300'), new Option('15 分钟', '900'), new Option('30 分钟', '1800'));
        duration.append(select);
        const feedback = element('p', 'agent-confirmation-feedback');
        feedback.setAttribute('role', 'status');
        const showStatus = grant => {
            feedback.textContent = grant?.active
                ? `本会话预授权剩余 ${grant.remaining} 次，有效至 ${new Date(grant.expires_at * 1000).toLocaleTimeString()}。可随时撤销；取消卡片不会撤销预授权。`
                : '默认关闭。启用后仅所选来源和类型的收藏添加可自动执行；删除、其他来源或类型仍需新确认。本卡仍需点击确认执行。';
        };
        showStatus(approval.scoped_trust);
        const grant = element('button', 'agent-confirmation-explain', '启用所选预授权');
        grant.type = 'submit';
        grant.dataset.trustGrant = '';
        const revoke = element('button', 'agent-confirmation-cancel', '撤销本会话预授权');
        revoke.type = 'button';
        form.append(tool, scope, count, duration, feedback, grant, revoke);
        const change = async operation => {
            if (busy) return;
            const owner = {sessionId, sessionGeneration: sessionLoadGeneration};
            const controls = [...card.querySelectorAll('button, input, select, textarea')];
            const disabled = controls.map(control => control.disabled);
            controls.forEach(control => { control.disabled = true; });
            form.setAttribute('aria-busy', 'true');
            setBusy(true, owner);
            feedback.style.minHeight = `${feedback.getBoundingClientRect().height}px`;
            feedback.textContent = operation === 'grant' ? '正在保存所选预授权，尚未执行本卡。' : '正在撤销预授权。';
            try {
                const payload = await fetchJSON('/api/agent/actions/trust', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({session_id: owner.sessionId, request_id: createId('trust'), operation,
                        ...(operation === 'grant' ? {plan_id: approval.plan_id, tool_name: approval.tool_name, scope: approval.trust_scope,
                            max_actions: Number(maxActions.value), ttl_seconds: Number(select.value)} : {})}),
                });
                if (isCurrentBusyOwner(owner)) {
                    showStatus(payload);
                    renderScopedTrust(payload);
                }
            } catch (error) {
                if (isCurrentBusyOwner(owner)) feedback.textContent = error.message || '保存失败，请核对后重试。';
            } finally {
                if (isCurrentBusyOwner(owner)) {
                    controls.forEach((control, index) => { control.disabled = disabled[index]; });
                    form.removeAttribute('aria-busy');
                    setBusy(false);
                }
            }
        };
        form.addEventListener('submit', event => { event.preventDefault(); change('grant'); });
        revoke.addEventListener('click', () => change('revoke'));
        details.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !busy) {
                event.preventDefault(); event.stopPropagation(); form.reset(); details.open = false;
                details.querySelector('summary').focus({preventScroll: true});
            }
        });
        details.append(form);
        return details;
    }

    function buildApproval(approval) {
        const card = element('section', 'agent-confirmation-card');
        if (String(approval.effect || '').toUpperCase() === 'DANGER') {
            card.classList.add('is-risk-danger');
        }
        card.dataset.planId = approval.plan_id || '';
        card.dataset.expiresAt = Number.isFinite(approval.expires_at) ? approval.expires_at * 1000 : Date.parse(approval.expires_at);
        const head = element('div', 'agent-confirmation-head');
        const heading = element('div', 'agent-confirmation-heading');
        const title = element('div', 'agent-confirmation-title');
        const confirmation = approval.confirmation && typeof approval.confirmation === 'object' ? approval.confirmation : {};
        title.append(
            element('span', '', '安全执行计划'),
            element('strong', '', String(confirmation.action || '确认后执行变更')),
        );
        heading.append(title);
        const risk = element('span', 'agent-confirmation-risk', String(approval.effect || 'WRITE').toUpperCase() === 'DANGER' ? '高风险' : '需确认');
        if (String(approval.effect || '').toUpperCase() === 'DANGER') risk.classList.add('is-danger');
        head.append(heading, risk);

        const intro = element('div', 'agent-confirmation-intro');
        intro.append(parseTextBlocks(String(confirmation.preflight_summary || '').trim() || publicSummary(approval.preview) || publicSummary(approval.result) || '预检已完成。'));
        const facts = element('dl', 'agent-confirmation-facts');
        const previewData = approval.preview?.data;
        for (const [key, value] of scalarPreviewRows(previewData, confirmation)) {
            const row = element('div', 'agent-confirmation-fact');
            row.append(element('dt', '', key), element('dd', '', value));
            facts.append(row);
        }
        const scope = buildApprovalScope(previewData);
        const details = element('dl', 'agent-confirmation-details');
        for (const [label, value] of [['执行影响', confirmation.impact], ['如何撤销', confirmation.reversibility]]) {
            const text = String(value || '').trim();
            if (!text) continue;
            const row = element('div', 'agent-confirmation-detail');
            row.append(element('dt', '', label), element('dd', '', text));
            details.append(row);
        }
        const status = element('div', 'agent-confirmation-status');
        const preflight = element('p', 'agent-confirmation-preflight');
        preflight.append(icon('shield-check'), element('span', '', '系统只冻结了计划，尚未写入任何变更。'));
        status.append(preflight);
        if (approval.expires_at) {
            const expiry = element('p', 'agent-confirmation-copy');
            expiry.append(icon('clock-3'), element('span', 'agent-confirmation-time-copy', `有效期至 ${approval.expires_at}`));
            status.append(expiry);
        }
        const actions = element('div', 'agent-confirmation-actions');
        const cancel = element('button', 'agent-confirmation-cancel', '取消');
        cancel.type = 'button';
        cancel.dataset.effectCancel = approval.plan_id || '';
        const confirm = element('button', 'agent-confirmation-submit', '确认执行');
        confirm.type = 'button';
        confirm.dataset.effectConfirm = approval.plan_id || '';
        const explain = element('button', 'agent-confirmation-explain', '只解释');
        explain.type = 'button';
        explain.dataset.effectExplain = approval.plan_id || '';
        actions.append(cancel, explain, confirm);
        status.append(element('p', 'agent-confirmation-copy', '普通讨论会保留本卡；取消或新的变更预检才会使原卡失效，有效期不延长。'));
        card.append(head, intro);
        if (facts.childElementCount) card.append(facts);
        if (scope) card.append(scope);
        if (details.childElementCount) card.append(details);
        const editor = buildConfirmationEditor(approval, card, confirm);
        if (editor) card.append(editor);
        const trust = buildScopedTrust(approval, card);
        if (trust) card.append(trust);
        card.append(status, actions);
        if (currentApprovalDiscard(card.dataset.planId)) {
            card.querySelectorAll('button, input, select, textarea').forEach(control => { control.disabled = true; });
        }
        renderConfirmationWait(card, approval.confirmation_retry);
        renderIcons(card);
        return card;
    }

    function approvalCooling(card) {
        const now = Date.now();
        const wait = card._confirmationWait;
        return Boolean(wait && (wait.deadline > now || Number(card.dataset.expiresAt) <= now));
    }

    function isConfirmationWait(retry, planId) {
        return retry?.execution_started === false && retry.plan_id === planId
            && ['automatic', 'manual'].includes(retry.origin);
    }

    function renderConfirmationWait(card, retry) {
        if (!card || !isConfirmationWait(retry, card.dataset.planId)) return;
        const planId = card.dataset.planId;
        const epoch = retry.rate_limit?.retry_at_epoch;
        const wait = {deadline: Number.isFinite(epoch) ? epoch * 1000 : 0};
        card._confirmationWait = wait;
        const expiresAt = Number(card.dataset.expiresAt);
        const confirm = card.querySelector('[data-effect-confirm]');
        const preflight = card.querySelector('.agent-confirmation-preflight span');
        const reason = retry.origin === 'automatic' ? '自动执行受限，未执行' : '确认受限，未执行';
        function tick(initial = false) {
            if ((!initial && !card.isConnected) || card._confirmationWait !== wait || card.classList.contains('is-expired')
                || currentApprovalDiscard(planId) || card.querySelector('.agent-confirmation-executing, form[aria-busy="true"]')
                || (activeRequest?.kind === 'pending_approval' && activeRequest.pendingCard === card)) return;
            const now = Date.now();
            const remaining = Math.max(0, wait.deadline - now);
            confirm.disabled = approvalCooling(card) || card.dataset.confirmationChanged === 'true';
            if (retry.origin === 'manual') confirm.textContent = '重试确认';
            const expired = expiresAt <= now;
            const expiresBeforeRetry = expiresAt <= wait.deadline;
            const text = expired ? '确认已过期' : expiresBeforeRetry ? '原卡将先过期，可取消'
                : remaining ? `${Math.ceil(remaining / 1000)} 秒后可手动确认`
                : wait.deadline ? '可手动确认或取消' : '请稍后手动确认，也可取消';
            if (preflight.textContent !== `${reason} · ${text}`) preflight.textContent = `${reason} · ${text}`;
            if (expired) return;
            const updateIn = Math.min(remaining && !expiresBeforeRetry ? Math.min(1000, remaining) : Infinity,
                expiresAt > now ? expiresAt - now : Infinity);
            if (Number.isFinite(updateIn)) setTimeout(tick, Math.min(updateIn, 2_147_483_647));
        }
        tick(true);
    }

    function showApproval(turn, approval) {
        if (approval.plan_id) expireVisibleApprovals(String(approval.plan_id));
        cancelTurnMarkdownRender(turn);
        turn.pendingMarkdown = '';
        const card = buildApproval(approval);
        // 预授权操作可能跳过确认卡，按最近记录回执的独立计划选择结果。
        const previousPlanId = [...(turn.effectReceipts?.keys() || [])].pop() || '';
        const receipt = trustedEffectReceipt(turn, previousPlanId);
        turn.activePlanId = String(approval.plan_id || '');
        if (receipt) {
            // 上一项操作的回执置顶，避免被读成新计划自身的结果。
            const previous = element('div', 'agent-confirmation-scope agent-confirmation-previous');
            const copy = element('div', 'agent-confirmation-result agent-rich-text');
            replaceRichText(copy, receipt);
            previous.append(element('h4', '', '上一项操作的执行结果'), copy);
            card.insertBefore(previous, card.querySelector('.agent-confirmation-intro'));
        }
        // 确认卡包含真实写操作按钮，不应继承消息入场位移动画；否则在快速
        // 预检完成时按钮会短暂移动，既影响触控，也会造成自动化点击不稳定。
        turn.item?.classList.add('is-confirmation');
        const container = turn.approvalContainer || turn.card;
        if (turn.processView) {
            container.before(turn.processView);
            turn.processView.hidden = !turn.activities?.size;
            setTurnStatus(turn, '等待确认', 'circle-pause');
        }
        container.replaceWith(card);
        turn.approvalContainer = null;
        turn.card = card;
        turn.approvalNode = card;
        card._agentTurn = turn;
        scrollToBottom();
    }

    function approvalTurnForCard(card) {
        if (card?._agentTurn) return card._agentTurn;
        const group = card?.closest('.agent-candidates');
        const turn = {
            item: card?.closest('.agent-message') || group || null,
            card,
            head: null,
            headText: null,
            text: null,
            rounds: new Map(),
            currentRound: 0,
            effectReceipts: new Map(),
            completedPlanIds: new Set(),
            approvalNode: card,
            approvalContainer: null,
            activePlanId: card?.dataset.planId || '',
            candidateGroup: group,
            candidateSelection: card?._candidateSelection || null,
            boundSelection: Boolean(group),
            requestMessage: '',
            pendingMarkdown: '',
            markdownTimer: null,
            markdownFrame: null,
            lastMarkdownRender: 0,
        };
        if (card) card._agentTurn = turn;
        return turn;
    }

    function showExecutingApproval(card, detail = '执行完成前不会接受另一项写操作。') {
        card.querySelectorAll('.agent-confirmation-editor').forEach(details => { details.open = false; });
        card.querySelectorAll('input, select, textarea').forEach(control => { control.disabled = true; });
        const preflight = card.querySelector('.agent-confirmation-preflight span');
        if (preflight) preflight.textContent = '已确认，正在等待实际执行结果。';
        const actions = card.querySelector('.agent-confirmation-actions');
        let copy = card.querySelector('.agent-confirmation-executing-copy');
        if (!copy) {
            const executing = element('div', 'agent-confirmation-executing');
            const mark = element('span', 'agent-confirmation-executing-mark');
            mark.append(icon('loader-circle'));
            copy = element('span', 'agent-confirmation-executing-copy');
            copy.append(element('strong', '', '正在执行已确认计划'), element('small', '', detail));
            executing.append(mark, copy);
            actions?.replaceChildren(executing);
            renderIcons(card);
        } else {
            copy.querySelector('small').textContent = detail;
        }
        return copy.querySelector('small');
    }

    function promoteTurnCard(turn) {
        if (turn?.approvalNode && turn.approvalNode === turn.card) restoreTurnFromApproval(turn, turn.card);
        if (!turn?.approvalContainer || turn.approvalContainer === turn.card) return;
        turn.approvalContainer.replaceWith(turn.card);
        turn.approvalContainer = null;
    }

    function restoreTurnFromApproval(turn, card) {
        const stream = createStreamingCard(turn);
        card.append(stream.card);
        Object.assign(turn, stream, {approvalNode: null});
        turn.approvalContainer = card;
        turn.item?.classList.remove('is-confirmation');
        renderIcons(stream.card);
    }

    function replaceApprovalWithResult(card, text, {error = false, cancelled = false, inactive = false} = {}) {
        const result = element('section', `agent-result-card${error ? ' is-interrupted' : ''}${cancelled || inactive ? ' agent-cancelled' : ''}`);
        const head = element('div', 'agent-stream-head');
        head.append(icon(error ? 'triangle-alert' : cancelled || inactive ? 'circle-stop' : 'circle-check-big'),
            element('span', '', error ? '执行失败' : cancelled ? '已取消' : inactive ? '计划已失效' : '执行完成'));
        const body = element('div', 'agent-stream-text agent-rich-text');
        replaceRichText(body, text);
        result.append(head, body);
        if (card.closest('.agent-candidates') && !cancelled && !inactive) {
            const link = element('a', 'agent-result-downloads', '查看下载任务');
            link.href = '/downloads';
            result.append(link);
        }
        const group = card.closest('.agent-candidates');
        card.replaceWith(result);
        renderIcons(result);
        syncCandidateButtons();
        if (!group) scrollToBottom();
    }

    function expireVisibleApprovals(keepPlanId = '') {
        transcript?.querySelectorAll('.agent-confirmation-card[data-plan-id]').forEach((card) => {
            if (card.dataset.planId === keepPlanId || card.classList.contains('is-expired')) return;
            card.classList.add('is-expired');
            card.querySelectorAll('.agent-confirmation-editor').forEach(details => { details.open = false; });
            card.querySelectorAll('button, input, select, textarea').forEach((button) => { button.disabled = true; });
            const status = card.querySelector('.agent-confirmation-preflight span');
            if (status) status.textContent = keepPlanId
                ? '已由新的计划替代，本计划不会执行。'
                : '该计划已取消或失效，不能再确认。';
        });
        syncCandidateButtons();
    }

    function handledCandidatePositions(receipt, target) {
        return receipt?.handled_by_target?.[target] ?? (receipt?.target === target ? receipt.handled_positions : []) ?? [];
    }

    function rememberCandidateEffectResult(turn, payload) {
        const receipt = payload.candidate_handling;
        const group = receipt
            ? [...(transcript?.querySelectorAll('.agent-candidates') || [])].find(card => card.dataset.candidateView === receipt.ref && card.dataset.expired !== 'true')
            : turn?.candidateGroup;
        const state = group?._candidateState;
        if (!state) return;
        if (receipt) {
            state.view.last_result = receipt;
            for (const pos of handledCandidatePositions(receipt, state.target)) state.selected.delete(pos);
        } else {
            // 已经保存的历史事件只有逐项回执。
            for (const item of payload.result?.data?.items ?? []) {
                if (['submitted', 'duplicate', 'manual_review'].includes(item?.status)) state.selected.delete(item.position);
            }
        }
        saveCandidateDraft(group);
        syncCandidateButtons();
    }

    function isTerminalEvent(event) {
        return ['turn.completed', 'turn.failed', 'turn.cancelled'].includes(event?.type);
    }

    function turnNotice(status) {
        return {waiting: '任务已交接，正在等待后续结果', approval_required: '等待下一项确认',
            failed: '请求失败', cancelled: '请求已停止', interrupted: '请求未能完成，状态已同步'}[status] || '本轮回复已结束';
    }

    function applyEvent(turn, event) {
        if (event?.event_id) {
            const identity = `${event.turn_id || ''}:${event.request_id || ''}:${event.event_id}`;
            turn.renderedEvents ||= new Set();
            if (turn.renderedEvents.has(identity)) return;
            turn.renderedEvents.add(identity);
        }
        const payload = event?.payload && typeof event.payload === 'object' ? event.payload : {};
        updateTurnActivity(turn, payload.activity);
        if (isTerminalEvent(event)) settleTurnActivities(turn);
        consumeTerminalTask(event);
        switch (event?.type) {
        case 'turn.started':
            turn.confirmationRequested = payload.kind === 'confirmation';
            turn.streamDisplayEnabled = payload.stream_display_enabled !== false;
            setTurnStatus(turn, payload.kind === 'confirmation' ? '正在执行已确认计划' : '正在理解任务');
            break;
        case 'capabilities.selected':
            setTurnStatus(turn, '已准备相关能力，正在规划');
            break;
        case 'model.started':
            turn.currentRound = Number(payload.round || turn.currentRound + 1);
            turn.rounds.set(turn.currentRound, '');
            setTurnStatus(turn, '正在思考');
            break;
        case 'model.delta': {
            if (turn.streamDisplayEnabled === false) break;
            const round = Number(payload.round || turn.currentRound || 1);
            const value = `${turn.rounds.get(round) || ''}${String(payload.delta || '')}`;
            turn.rounds.set(round, value);
            if (value.trim() && turn.headText?.textContent !== '正在回复') setTurnStatus(turn, '正在回复', 'pen-line');
            renderTurnMarkdown(turn, value);
            break;
        }
        case 'model.reasoning_summary.delta': {
            if (typeof payload.delta !== 'string' || !payload.delta) break;
            const round = Number(payload.round || turn.currentRound || 1);
            const id = `reasoning:${round}:${payload.summary_id || ''}`;
            const previous = turn.activities?.get(`reasoning:${id}`)?.text || '';
            updateTurnActivity(turn, {id, kind: 'reasoning', text: clipText(previous + payload.delta, MAX_REASONING_TEXT)});
            break;
        }
        case 'model.tool_call':
        case 'tool.started':
            setTurnStatus(turn, '正在处理');
            break;
        case 'tool.progress': {
            if (Object.prototype.hasOwnProperty.call(payload, 'candidate_view') && payload.candidate_view === null) removeCandidateView(turn);
            const summary = payload.phase === 'background_job' && typeof payload.summary === 'string'
                ? payload.summary.trim() : publicSummary(payload);
            if (summary) setTurnStatus(turn, summary.slice(0, 100));
            break;
        }
        case 'tool.completed':
            if (payload.result?.candidate_view) renderCandidateView(turn, payload.result.candidate_view);
            else if (Object.prototype.hasOwnProperty.call(payload.result || {}, 'candidate_view')) removeCandidateView(turn);
            break;
        case 'tool.failed':
            setTurnStatus(turn, '正在调整方案');
            break;
        case 'effect.preview_started':
            setTurnStatus(turn, '正在生成安全变更预览');
            break;
        case 'effect.approval_required':
            if (payload.plan) {
                showApproval(turn, {
                    plan_id: payload.plan.plan_id,
                    tool_name: payload.plan.tool_name || payload.tool,
                    effect: payload.plan.effect,
                    preview: payload.plan.preview || {},
                    result: payload.result || {},
                    confirmation: payload.plan.confirmation || {},
                    expires_at: payload.plan.expires_at || '',
                    editing: payload.plan.editing,
                    trust_eligible: payload.plan.trust_eligible,
                    trust_scope: payload.plan.trust_scope,
                });
            }
            break;
        case 'effect.completed': {
            if (payload.scoped_trust) renderScopedTrust(payload.scoped_trust);
            const planId = String(payload.plan_id || turn.activePlanId || '');
            rememberEffectReceipt(turn, planId, payload);
            if (planId) turn.completedPlanIds?.add(planId);
            rememberCandidateEffectResult(turn, payload);
            break;
        }
        case 'effect.failed': {
            rememberCandidateEffectResult(turn, payload);
            const planId = String(payload.plan_id || turn.activePlanId || '');
            rememberEffectReceipt(turn, planId, payload);
            turn.effectError = String(payload.message || '操作未能确认，请以服务端回执核对。').trim();
            break;
        }
        case 'turn.completed': {
            const status = String(payload.status || '').toLowerCase();
            turn.completionStatus = status || 'success';
            turn.waiting = status === 'waiting';
            if (status === 'approval_required') {
                renderConfirmationWait(turn.approvalNode, payload.confirmation_retry);
                break;
            }
            const answer = typeof payload.answer === 'string' ? payload.answer : '';
            if (status === 'effect_completed' && !answer.trim()) finalizeError(turn, `${unconfirmedEffectMessage}服务端未提供最终答复。`);
            else finalizeAnswer(turn, answer);
            break;
        }
        case 'turn.failed':
            finalizeError(turn, turn.effectError || payload.message || 'Agent 暂时无法完成该请求。');
            break;
        case 'turn.cancelled':
            finalizeError(turn, '本轮处理已停止。', {cancelled: true});
            break;
        default:
            break;
        }
    }

    async function readEventStream(response, consume) {
        if (!response.ok) {
            const text = await response.text();
            let message = `请求失败（HTTP ${response.status}）`;
            try { message = JSON.parse(text).error || message; } catch (_) { /* non-json */ }
            const error = new Error(message);
            error.httpStatus = response.status;
            throw error;
        }
        if (!response.body?.getReader) throw new Error('当前浏览器不支持流式响应');
        const reader = response.body.getReader();
        const decoder = new TextDecoder('utf-8', {fatal: true});
        let buffer = '';
        try {
            while (true) {
                const {value, done} = await reader.read();
                if (value) buffer += decoder.decode(value, {stream: !done});
                let lineEnd = buffer.indexOf('\n');
                while (lineEnd >= 0) {
                    const line = buffer.slice(0, lineEnd).trim();
                    buffer = buffer.slice(lineEnd + 1);
                    if (line) {
                        const event = JSON.parse(line);
                        consume(event);
                        if (isTerminalEvent(event)) {
                            // 业务终态已经持久化，不等待HTTP EOF，更不能让迟到Abort覆盖结果。
                            reader.cancel().catch(() => {});
                            return event;
                        }
                    }
                    lineEnd = buffer.indexOf('\n');
                }
                if (done) break;
            }
            buffer += decoder.decode();
            if (buffer.trim()) {
                const event = JSON.parse(buffer.trim());
                consume(event);
                if (isTerminalEvent(event)) return event;
            }
            return null;
        } finally {
            try { reader.releaseLock(); } catch (_) { /* already released */ }
        }
    }

    async function fetchJSON(url, options = {}) {
        const response = await fetch(url, options);
        const text = await response.text();
        let payload = {};
        if (text) {
            try { payload = JSON.parse(text); } catch (_) { payload = {}; }
        }
        if (!response.ok) {
            const error = new Error(payload.error || (typeof payload.detail === 'string' ? payload.detail : '') || `请求失败（HTTP ${response.status}）`);
            error.status = response.status;
            error.payload = payload;
            throw error;
        }
        return payload;
    }

    function isCurrentSessionOwner(owner) {
        return Boolean(owner && owner.sessionId === sessionId && owner.sessionGeneration === sessionLoadGeneration);
    }

    function isCurrentActiveRequest(active) {
        return activeRequest === active && isCurrentSessionOwner(active);
    }

    function clearActiveObservation(active) {
        if (active?.pollTimer) clearTimeout(active.pollTimer);
        if (active) active.pollTimer = null;
        active?.observerController?.abort();
        if (active) active.observerController = null;
    }

    function invalidateActiveRequest() {
        const active = activeRequest;
        if (!active) return;
        activeRequest = null;
        window.clearInterval(elapsedTimer);
        elapsedTimer = null;
        clearActiveObservation(active);
        active.controller?.abort();
    }

    function clearReceiptObserverForNewRequest() {
        if (activeRequest?.receiptOnly) invalidateActiveRequest();
    }

    function sameActiveTurn(turn, active) {
        if (!turn || String(turn.request_id || '') !== active.requestId) return false;
        if (active.turnId && turn.turn_id && String(turn.turn_id) !== active.turnId) return false;
        if (active.kernelGeneration != null && turn.generation != null
            && String(turn.generation) !== String(active.kernelGeneration)) return false;
        return true;
    }

    async function reconcilePendingApprovals(active, {replacementFor = ''} = {}) {
        const rejectedPlanId = replacementFor || (active?.kind === 'confirm' ? active.turn?.activePlanId : '');
        if (!isCurrentActiveRequest(active)
            || (!rejectedPlanId && !transcript?.querySelector('.agent-confirmation-card[data-plan-id]:not(.is-expired)'))) return;
        const controller = new AbortController();
        const abort = () => controller.abort();
        const timeout = window.setTimeout(abort, 3000);
        active.controller.signal.addEventListener('abort', abort, {once: true});
        try {
            const payload = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(active.sessionId)}`, {
                signal: controller.signal, cache: 'no-store',
                headers: {'X-Agent-Request-Id': active.requestId},
            });
            if (!isCurrentActiveRequest(active) || payload?.session_id !== active.sessionId
                || configureDraftScope(payload.draft_scope) || !isCurrentActiveRequest(active)) return;
            // protected 会暂时隐藏已接管的票据；其它活动轮次也不能作为本轮的撤卡依据。
            if (payload.active_turn && (payload.active_turn.protected || !sameActiveTurn(payload.active_turn, active))) return;
            if (rejectedPlanId) {
                const planId = payload.pending_approval?.plan_id;
                if (payload.active_turn || !planId || (replacementFor ? planId === rejectedPlanId : planId !== rejectedPlanId)) return;
                if (replacementFor) {
                    if (currentApprovalDiscard(planId)?.settled) return;
                    if (!transcript?.querySelector(`.agent-confirmation-card:not(.is-expired)[data-plan-id="${CSS.escape(planId)}"]`)) {
                        renderRecoveredApproval({...payload.pending_approval, scoped_trust: payload.scoped_trust}, {scroll: false});
                    }
                    expireVisibleApprovals(planId);
                    return true;
                }
                // HTTP 429 只恢复只读核实的同一待确认计划。
                const card = buildApproval({...payload.pending_approval, scoped_trust: payload.scoped_trust});
                card._candidateSelection = active.turn.candidateSelection;
                active.turn.card.after(card);
                approvalTurnForCard(card);
                expireVisibleApprovals(rejectedPlanId);
                return true;
            }
            // 缺少本轮终态的旧/缺省快照不能证明票据已撤销。
            if (!sameActiveTurn(payload.last_turn, active) || payload.last_turn.status === 'interrupted') return;
            if (payload.pending_approval === null) expireVisibleApprovals();
            else if (payload.pending_approval?.plan_id) expireVisibleApprovals(String(payload.pending_approval.plan_id));
        } catch (_) {
            // 无法核实就保持现状，不把网络故障伪装成取消，也不重放写操作。
        } finally {
            window.clearTimeout(timeout);
            active.controller.signal.removeEventListener('abort', abort);
        }
    }

    function activeProgressText(turn, active) {
        const detail = String(turn?.detail || '').trim();
        if (active.cancelAccepted || turn?.status === 'cancelling') {
            return detail ? `正在停止 · ${detail}` : '正在停止';
        }
        return detail || '后台仍在处理';
    }

    function prepareActiveStatus(active, detail = '') {
        if (active.kind === 'pending_approval' && active.pendingCard?.isConnected) {
            active.pendingCard.querySelectorAll('button').forEach(button => { button.disabled = true; });
            active.statusNode = active.pendingCard.querySelector('.agent-confirmation-preflight span');
            detail = `尚未执行 · ${detail || '正在完成预览'}`;
        } else if (active.kind === 'candidate_preview' && active.candidateGroup?.isConnected) {
            let status = active.candidateGroup.querySelector('[data-agent-active-status]');
            if (!status) {
                status = element('p', 'agent-candidates-note agent-candidate-feedback');
                status.dataset.agentActiveStatus = 'true';
                active.candidateGroup._candidateState?.output.append(status);
            }
            active.statusNode = status;
        } else if (active.kind === 'confirm' && active.pendingCard?.isConnected) {
            active.statusNode = showExecutingApproval(active.pendingCard, detail || '正在等待实际执行结果。');
            active.statusNode.dataset.agentActiveStatus = 'true';
        } else if (active.turn?.headText?.isConnected) {
            active.statusNode = active.turn.headText;
            active.statusNode.dataset.agentActiveStatus = 'true';
        } else if (active.candidateGroup?.isConnected) {
            let status = active.candidateGroup.querySelector('[data-agent-active-status]');
            if (!status) {
                status = element('p', 'agent-candidates-note agent-candidate-feedback');
                status.dataset.agentActiveStatus = 'true';
                active.candidateGroup._candidateState?.output.append(status);
            }
            active.statusNode = status;
        }
        if (active.statusNode && detail) active.statusNode.textContent = detail;
        if (active.candidateGroup?.isConnected) {
            active.candidateGroup.dataset.previewing = 'true';
            active.candidateGroup.querySelectorAll('[data-effect-confirm]').forEach(button => { button.disabled = true; });
        }
    }

    function updateActiveProgress(active, turn) {
        if (!isCurrentActiveRequest(active)) return;
        active.turnId = active.turnId || String(turn.turn_id || '');
        active.kernelGeneration = active.kernelGeneration ?? turn.generation;
        active.protected = turn.protected === true;
        if (active.turn) {
            for (const event of turn.events || []) {
                if (sameActiveTurn(event, active)) applyEvent(active.turn, event);
            }
            if (active.turn.markdownTimer !== null || active.turn.markdownFrame !== null) {
                renderTurnMarkdown(active.turn, active.turn.pendingMarkdown, {immediate: true});
            }
        }
        const detail = activeProgressText(turn, active);
        prepareActiveStatus(active, detail);
        setBusy(true);
    }

    function scheduleActiveObservation(active, delay = SESSION_POLL_INTERVAL_MS) {
        if (!isCurrentActiveRequest(active) || active.pollTimer) return;
        active.pollTimer = window.setTimeout(() => {
            active.pollTimer = null;
            observeActiveSession(active);
        }, delay);
    }

    function receiptSnapshotKey(payload) {
        return JSON.stringify([payload.messages, payload.pending_approval, payload.candidate_view, payload.scoped_trust]);
    }

    function finishReceiptObservation(active, {completed = false} = {}) {
        if (!isCurrentActiveRequest(active)) return;
        clearActiveObservation(active);
        activeRequest = null;
        active.observing = false;
        active.controller?.abort();
        if (completed) receiptObservationWindows.delete(active.sessionId);
    }

    function scheduleReceiptObservation(active) {
        if (!isCurrentActiveRequest(active)) return;
        const receiptWindow = receiptObservationWindows.get(active.sessionId);
        const elapsed = receiptWindow ? Date.now() - receiptWindow.startedAt : RECEIPT_OBSERVATION_MAX_MS;
        if (!receiptWindow || receiptWindow.polls >= RECEIPT_POLL_LIMIT || elapsed >= RECEIPT_OBSERVATION_MAX_MS) {
            finishReceiptObservation(active);
            return;
        }
        const delay = Math.min(active.receiptPollDelay, RECEIPT_OBSERVATION_MAX_MS - elapsed);
        active.receiptPollDelay = Math.min(RECEIPT_POLL_MAX_INTERVAL_MS, delay * 2);
        scheduleActiveObservation(active, delay);
    }

    function startReceiptObservation(active, payload = null) {
        if (!isCurrentActiveRequest(active)) return;
        // 仅已明确交接的任务继续观察；普通完成/失败/确认卡不能被一次
        // 额外的会话恢复覆盖。正在跟踪的旧任务在新回合结束后继续核验。
        const handedOff = active.turn?.waiting || [...(active.turn?.effectReceipts?.values() || [])]
            .some(record => record.followupPending);
        if (!payload && !handedOff && !receiptObservationWindows.has(active.sessionId)) return;
        const newForegroundTurn = !active.receiptOnly
            && (active.kind === 'query' || active.kind === 'confirm');
        active.receiptOnly = true;
        active.observing = true;
        if (newForegroundTurn || !receiptObservationWindows.has(active.sessionId)) {
            receiptObservationWindows.set(active.sessionId, {startedAt: Date.now(), polls: 0});
        }
        active.receiptPollDelay = RECEIPT_POLL_INTERVAL_MS;
        if (payload) active.receiptSnapshotKey = receiptSnapshotKey(payload);
        if (!payload && handedOff) pendingSessionEffects = true;
        if (active.candidateGroup?.isConnected) active.candidateGroup.dataset.previewing = 'false';
        setBusy(false);
        resizePrompt();
        if (document.hidden) {
            receiptResumeNeeded = true;
            invalidateActiveRequest();
            return;
        }
        receiptResumeNeeded = false;
        if (payload || active.turn?.waiting) scheduleReceiptObservation(active);
        else observeActiveSession(active);
    }

    function pauseReceiptObservation() {
        if (!activeRequest?.receiptOnly) return;
        receiptResumeNeeded = true;
        invalidateActiveRequest();
    }

    function resumeReceiptObservation() {
        if (document.hidden || viewingChannel || !receiptResumeNeeded) return;
        if (receiptResumeInFlight) {
            receiptResumeRequested = true;
            return;
        }
        receiptResumeNeeded = false;
        receiptResumeInFlight = true;
        const targetId = sessionId;
        loadSession(targetId, {closeHistory: false, preserveScroll: true})
            .then((loaded) => {
                if (!loaded && sessionId === targetId) receiptResumeNeeded = true;
            })
            .finally(() => {
                receiptResumeInFlight = false;
                if (receiptResumeRequested) {
                    receiptResumeRequested = false;
                    resumeReceiptObservation();
                }
            });
    }

    function finishObservedTurn(active, payload, lastTurn) {
        if (!isCurrentActiveRequest(active) || !sameActiveTurn(lastTurn, active)) return;
        clearActiveObservation(active);
        active.controller?.abort();
        const {pendingCard} = renderSessionSnapshot(payload, {active, terminalTurn: lastTurn, preserveScroll: true});
        setBusy(false);
        resizePrompt();
        const waitNotice = isConfirmationWait(lastTurn.confirmation_retry, pendingCard?.dataset.planId)
            ? pendingCard.querySelector('.agent-confirmation-preflight span')?.textContent : '';
        announce(responseStatus, waitNotice || turnNotice(lastTurn.status));
        refreshSessions({quiet: true});
        if (Number(payload.pending_effect_count) > 0) {
            startReceiptObservation(active, payload);
        } else {
            activeRequest = null;
        }
    }

    function stopActiveUnconfirmed(active, message) {
        if (!isCurrentActiveRequest(active)) return;
        settleTurnActivities(active.turn);
        clearActiveObservation(active);
        activeRequest = null;
        active.controller?.abort();
        if (active.turn?.effectReceipts?.size) {
            finalizeError(active.turn, message);
        } else if (active.turn?.card) {
            active.turn.card.classList.remove('agent-streaming');
            active.turn.card.classList.add('is-interrupted');
        }
        if (active.statusNode?.isConnected) active.statusNode.textContent = message;
        if (active.candidateGroup?.isConnected) active.candidateGroup.dataset.previewing = 'false';
        setBusy(false);
        resizePrompt();
        announce(responseStatus, message);
    }

    async function observeActiveSession(active) {
        if (!isCurrentActiveRequest(active)) return;
        if (active.receiptOnly && document.hidden) {
            pauseReceiptObservation();
            return;
        }
        if (active.receiptOnly && active.observerController) return;
        if (active.receiptOnly) {
            const receiptWindow = receiptObservationWindows.get(active.sessionId);
            if (!receiptWindow || receiptWindow.polls >= RECEIPT_POLL_LIMIT
                || Date.now() - receiptWindow.startedAt >= RECEIPT_OBSERVATION_MAX_MS) {
                finishReceiptObservation(active);
                return;
            }
            receiptWindow.polls += 1;
        }
        const controller = new AbortController();
        active.observerController = controller;
        try {
            const payload = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(active.sessionId)}`, {signal: controller.signal, cache: 'no-store', headers: {'X-Agent-Request-Id': active.requestId}});
            if (!isCurrentActiveRequest(active)) return;
            if (configureDraftScope(payload.draft_scope) || !isCurrentActiveRequest(active)) return;
            if (payload?.session_id !== active.sessionId || !Array.isArray(payload?.messages)) throw new Error('会话状态响应无效');
            const hasPendingEffects = updatePendingSessionEffects(payload);
            renderTaskSnapshot(payload.task);
            if (active.receiptOnly) {
                if (payload.active_turn) {
                    finishReceiptObservation(active);
                    return;
                }
                const snapshotKey = receiptSnapshotKey(payload);
                const changed = active.receiptSnapshotKey !== snapshotKey;
                if (changed || !hasPendingEffects) {
                    const lastTurn = payload.last_turn;
                    const terminalTurn = lastTurn
                        && lastTurn.status !== 'completed'
                        ? lastTurn : null;
                    // 首次观察同一交接只建立快照基线，保留正在显示的消息与卡片。
                    if (active.receiptSnapshotKey != null || !sameActiveTurn(lastTurn, active) || lastTurn.status !== 'waiting') {
                        renderSessionSnapshot(payload, {active, terminalTurn, preserveScroll: true});
                    }
                    active.receiptSnapshotKey = snapshotKey;
                }
                if (hasPendingEffects) scheduleReceiptObservation(active);
                else {
                    finishReceiptObservation(active, {completed: true});
                    refreshSessions({quiet: true});
                }
                return;
            }
            active.pollDelay = SESSION_POLL_INTERVAL_MS;
            const lastTurn = payload.last_turn;
            if (sameActiveTurn(lastTurn, active)) {
                finishObservedTurn(active, payload, lastTurn);
                return;
            }
            if (payload.active_turn) {
                if (!sameActiveTurn(payload.active_turn, active)) {
                    stopActiveUnconfirmed(active, '会话已有新轮次，原请求状态未确认；请刷新核对。');
                    return;
                }
                active.missingSnapshots = 0;
                if (payload.active_turn.status === 'cancelling') active.cancellationObserved = true;
                updateActiveProgress(active, payload.active_turn);
            } else {
                active.missingSnapshots = (active.missingSnapshots || 0) + 1;
                if (active.missingSnapshots >= 3) {
                    stopActiveUnconfirmed(active, '任务状态未确认：会话中没有匹配的活动轮次或终态；不会自动重试。');
                    return;
                }
            }
            scheduleActiveObservation(active);
        } catch (error) {
            if (!isCurrentActiveRequest(active) || error?.name === 'AbortError') return;
            if (active.receiptOnly) {
                scheduleReceiptObservation(active);
                return;
            }
            active.pollDelay = Math.min(SESSION_POLL_MAX_INTERVAL_MS, Math.max(SESSION_POLL_INTERVAL_MS, (active.pollDelay || SESSION_POLL_INTERVAL_MS) * 2));
            announce(responseStatus, active.cancelAccepted
                ? '停止请求已受理，正在核对最终状态'
                : '连接中断，正在只读核对任务状态');
            scheduleActiveObservation(active, active.pollDelay);
        } finally {
            if (active.observerController === controller) active.observerController = null;
        }
    }

    function startActiveObservation(active) {
        if (!isCurrentActiveRequest(active)) return;
        settleTurnActivities(active.turn);
        active.observing = true;
        prepareActiveStatus(active, active.statusNode?.textContent || '正在只读核对任务状态');
        announce(responseStatus, active.cancelNotice || (active.cancelAccepted
            ? '停止请求已受理，正在核对最终状态' : '连接中断，正在只读核对任务状态'));
        observeActiveSession(active);
    }

    function streamFailureMessage(turn, error) {
        if (turn?.effectError) return turn.effectError;
        if (Number.isInteger(error?.httpStatus)) {
            const reason = String(error.message || `请求失败（HTTP ${error.httpStatus}）`).trim();
            return `${reason}\n\n⚠️ 请核对状态，不要重复提交。`;
        }
        return STREAM_INTERRUPTED_NOTICE;
    }

    function isCurrentBusyOwner(owner) {
        return busyOwner === owner && isCurrentSessionOwner(owner);
    }

    function setBusy(value, owner = null) {
        busy = Boolean(value);
        busyOwner = owner;
        if (owner) ++sessionSnapshotRequest;
        updateTurnElapsed(activeRequest?.turn);
        if (busy && elapsedTimer === null) elapsedTimer = window.setInterval(() => updateTurnElapsed(activeRequest?.turn), 1000);
        else if (!busy) {
            window.clearInterval(elapsedTimer);
            elapsedTimer = null;
        }
        if (promptInput) promptInput.disabled = false;
        sendButton?.setAttribute('aria-busy', String(busy));
        syncSend();
        syncCandidateButtons();
        if (busy) clearTaskRecovery();
        else void loadTaskRecovery();
    }

    function updatePendingSessionEffects(payload) {
        const pending = Number(payload.pending_effect_count) > 0;
        if (pending !== pendingSessionEffects) {
            pendingSessionEffects = pending;
            syncSend();
        }
        return pending;
    }

    function syncSend() {
        const stopping = sessionStopOwners.has(sessionId);
        const inputBlocked = busy || stopping;
        const showStop = inputBlocked || pendingSessionEffects;
        submitSlot?.toggleAttribute('data-background-wait', pendingSessionEffects && !magnetCheck);
        if (magnetCancelButton) magnetCancelButton.hidden = !magnetCheck;
        if (sendButton) {
            sendButton.hidden = inputBlocked || Boolean(magnetCheck) || !promptInput?.value.trim();
            sendButton.disabled = sendButton.hidden || initialRestore;
        }
        if (sessionStopButton) {
            sessionStopButton.hidden = !showStop || Boolean(magnetCheck);
            sessionStopButton.disabled = initialRestore || stopping;
            sessionStopButton.setAttribute('aria-busy', String(stopping));
        }
        if (attachButton) attachButton.disabled = initialRestore || Boolean(startupController);
        nextActions?.querySelectorAll('[data-agent-action-key]').forEach(button => { button.disabled = inputBlocked || initialRestore || Boolean(magnetCheck); });
    }

    function resizePrompt() {
        if (!promptInput) return;
        promptInput.style.height = 'auto';
        promptInput.style.height = `${Math.min(160, Math.max(44, promptInput.scrollHeight))}px`;
        syncSend();
        syncViewportHeight();
    }

    function canSendQuery() {
        return !busy && !initialRestore && !viewingChannel && !sessionStopOwners.has(sessionId);
    }

    function clearPrompt() {
        promptInput.value = '';
        saveDraft();
        resizePrompt();
    }

    function openMagnetCard(url) {
        clearPrompt();
        void createDownloadCard({url});
    }

    function cancelMagnetCheck() {
        if (!magnetCheck) return;
        magnetCheck = null;
        syncSend();
    }

    function magnetNotice(message) {
        announce(responseStatus, message);
        window.showToast?.(message, 'warning');
    }

    async function routeMagnet(message, {sendToChat = false} = {}) {
        if (!magnetDialog) {
            magnetNotice('磁力预览暂不可用，请稍后重试。');
            return;
        }
        const owner = {
            sessionId, sessionGeneration: sessionLoadGeneration, draft: promptInput.value,
            replyTo: replyDraft, message, sendToChat,
        };
        const stillCurrent = () => magnetCheck === owner && isCurrentSessionOwner(owner)
            && promptInput.value === owner.draft && replyDraft === owner.replyTo;
        magnetCheck = owner;
        syncSend();
        announce(responseStatus, '正在检查磁力链接');
        let data;
        try {
            data = await magnetBatch.preview(message, {automatic: true});
        } catch (error) {
            if (stillCurrent()) magnetNotice(error.message || '磁力预览失败，请重试。');
        } finally {
            if (!stillCurrent()) {
                magnetBatch.discard(data?.token);
                data = null;
            }
            if (magnetCheck === owner) cancelMagnetCheck();
        }
        if (!data) return;
        if (data.chat === true) {
            if (!owner.sendToChat) return;
            if (message.length > promptLimit) magnetNotice('对话内容过长，请缩短问题后重试。');
            else if (canSendQuery()) void sendChatQuery(message);
            return;
        }
        if (magnetDialog.open(promptInput, {text: message, prepared: data}) && data.items.length) clearPrompt();
    }

    function queryRequest(message, requestId, signal, selection = null, targetSessionId = sessionId, actionKey = '', replyTo = '', candidateRef = '') {
        const receiptIds = !replyTo && !selection && !actionKey && !viewingChannel && targetSessionId === sessionId
            ? recentDownloadRequestIds(targetSessionId) : [];
        return fetch('/api/agent/query', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({session_id: targetSessionId, request_id: requestId, stream: true,
                ...(actionKey ? {action_key: actionKey} : {message, ...(selection ? {selection} : {}),
                    ...(replyTo ? {reply_to: {text: replyTo, ...(candidateRef ? {candidate_ref: candidateRef} : {})}} : {}),
                    ...(receiptIds.length ? {download_request_ids: receiptIds} : {})})}),
            signal,
        });
    }

    let taskRecoveryBar = null;
    let taskRecoveryLoad = 0;
    let taskRecoverySnapshot;
    let taskRecoveryRequest = null;

    function taskRecoverySnapshotKey(task) {
        if (task === undefined) return 'unknown';
        if (task === null) return 'empty';
        return JSON.stringify([task?.task_id, task?.epoch, task?.revision, task?.status]);
    }

    function updateTaskRecoverySnapshot(task) {
        const changed = taskRecoverySnapshotKey(task) !== taskRecoverySnapshotKey(taskRecoverySnapshot);
        taskRecoverySnapshot = task;
        if (changed) clearTaskRecovery();
    }

    function clearTaskRecovery() {
        ++taskRecoveryLoad;
        taskRecoveryRequest?.controller.abort();
        taskRecoveryRequest = null;
        taskRecoveryBar?.remove();
        taskRecoveryBar = null;
    }

    async function loadTaskRecovery() {
        if (viewingChannel || busy || initialRestore) return;
        // 明确无任务或已结束时无需补读；旧快照未提供 task 时仍向宿主核对恢复入口。
        if (taskRecoverySnapshot === null || ['complete', 'cancelled'].includes(classifyPublicTask(taskRecoverySnapshot))) return;
        const owner = {sessionId, sessionGeneration: sessionLoadGeneration};
        const key = JSON.stringify([owner.sessionId, owner.sessionGeneration, taskRecoverySnapshotKey(taskRecoverySnapshot)]);
        // 同一次快照恢复的多个 UI 收尾只共用在途读取，显式刷新与下一轮仍读取最新额度。
        if (taskRecoveryRequest?.key === key) return taskRecoveryRequest.promise;
        taskRecoveryRequest?.controller.abort();
        const revision = ++taskRecoveryLoad;
        const controller = new AbortController();
        const request = {key, controller, promise: null};
        taskRecoveryRequest = request;
        request.promise = (async () => {
            const timeout = window.setTimeout(() => controller.abort(), 5000);
            try {
                const payload = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(owner.sessionId)}/task-recovery`, {
                    cache: 'no-store', signal: controller.signal,
                });
                if (revision !== taskRecoveryLoad || !isCurrentSessionOwner(owner) || viewingChannel || busy || controller.signal.aborted) return;
                if (payload.session_id !== owner.sessionId) { clearTaskRecovery(); return; }
                const recovery = payload.task_recovery;
                if (recovery && Object.hasOwn(recovery, 'task')) renderTaskSnapshot(recovery.task);
                renderTaskRecovery(recovery, owner);
            } catch (_) {
                if (revision === taskRecoveryLoad && isCurrentSessionOwner(owner)) clearTaskRecovery();
            } finally {
                window.clearTimeout(timeout);
                if (taskRecoveryRequest === request) taskRecoveryRequest = null;
            }
        })();
        return request.promise;
    }

    function renderTaskRecovery(task, owner) {
        taskRecoveryBar?.remove();
        taskRecoveryBar = null;
        const recoveryNotice = task?.recovery_message || (task?.reason === 'confirmation_unavailable'
            ? '暂时无法核对确认计划，请稍后刷新任务状态。' : '');
        if (!task?.task_id || (!task.can_resume && !task.budget_exhausted && !recoveryNotice) || viewingChannel
            || ['complete', 'completed', 'cancelled'].includes(task.status)) return;
        const bar = document.createElement('div');
        bar.className = 'agent-task-recovery';
        bar.setAttribute('role', 'status');
        const description = document.createElement('p');
        const grant = Boolean(task.budget_exhausted);
        const budget = task.budget || {};
        const reservationBlocked = Number.isFinite(budget.next_model_tokens);
        const exhaustedDescription = reservationBlocked ? '剩余额度不足以下一次模型请求。' : '当前任务预算已用完。';
        const allowed = !recoveryNotice && (grant ? Boolean(task.grant?.available) : Boolean(task.can_resume));
        description.textContent = task.reason === 'confirmation_pending'
            ? '已有冻结计划等待确认，请先查看当前确认卡或取消计划。'
            : recoveryNotice
                ? recoveryNotice
            : task.grant?.blocked_reason === 'configured_limit_below_spent'
                ? '宿主已收紧任务限额，追加一轮仍不足以继续；本次未消耗追加次数。请调整预算设置或缩小剩余任务范围。'
            : task.grant?.blocked_reason === 'next_model_reservation_unaffordable'
                ? `${exhaustedDescription}追加一轮仍不足以继续。请查看已完成结果并缩小剩余任务范围。`
            : allowed
            ? (grant ? `${exhaustedDescription}可明确追加一轮受限预算，从已保存进度继续。` : '任务已保存进度，可继续处理尚未完成的部分。')
            : reservationBlocked ? `${exhaustedDescription}当前不能再次追加。请查看已完成结果并缩小剩余任务范围。`
            : '当前任务预算已用完，不能再次追加。请查看已完成结果并缩小剩余任务范围。';
        if (allowed && grant) {
            const increment = task.grant?.increment || {};
            const additions = [['model', '模型轮次'], ['tool', '工具调用'], ['token', '估算 Token 额度'], ['active', '活跃执行秒']]
                .filter(([key]) => Number.isFinite(increment[key])).map(([key, label]) => `${label} ${increment[key]}`);
            if (additions.length) description.textContent += ` 本次追加上限：${additions.join('，')}。`;
        }
        const usage = [['model', '模型轮次'], ['tool', '工具调用'], ['token', '估算 Token 额度'], ['active', '活跃执行秒']]
            .filter(([key]) => Number.isFinite(budget.used?.[key]) && Number.isFinite(budget.limit?.[key]))
            .map(([key, label]) => `${label} ${Math.round(budget.used[key])}/${budget.limit[key]}`);
        if (usage.length) description.textContent += ` 已用/上限：${usage.join('，')}。`;
        if (Number.isFinite(budget.limit?.token) || Number.isFinite(task.grant?.increment?.token)) {
            description.textContent += ' Token 是任务预算的估算额度，不代表实际计费用量。';
        }
        bar.append(description);
        if (allowed) {
            const resume = document.createElement('button');
            resume.type = 'button';
            resume.className = 'agent-retry-immediate';
            resume.textContent = grant ? `追加一轮预算并继续（剩余 ${task.grant.remaining_grants} 次）` : '从已保存进度继续';
            resume.addEventListener('click', () => {
                if (isCurrentSessionOwner(owner) && !viewingChannel) void resumeSavedTask(task, grant);
            });
            bar.append(resume);
        }
        const refresh = document.createElement('button');
        refresh.type = 'button';
        refresh.className = 'agent-retry-draft';
        refresh.textContent = '刷新任务状态';
        refresh.addEventListener('click', () => { void loadTaskRecovery(); });
        bar.append(refresh);
        composer?.before(bar);
        taskRecoveryBar = bar;
    }

    async function resumeSavedTask(task, grant) {
        if (!canSendQuery()) return;
        clearReceiptObserverForNewRequest();
        clearTaskRecovery();
        ++sessionLoadGeneration;
        appendUser(grant ? '追加一轮预算并继续已保存任务' : '从已保存进度继续', {at: Math.floor(Date.now() / 1000)});
        const turn = createAssistantTurn();
        turn.boundSelection = true;
        const active = {
            controller: new AbortController(), requestId: createId('resume'), turn, sessionId,
            sessionGeneration: sessionLoadGeneration, kind: 'resume', turnId: '',
            pollTimer: null, observerController: null, observing: false, protected: false, cancelAccepted: false,
        };
        activeRequest = active;
        setBusy(true);
        announce(responseStatus, '正在核对已保存任务及本次明确授权');
        try {
            const response = await fetch('/api/agent/tasks/resume', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, signal: active.controller.signal,
                body: JSON.stringify({session_id: active.sessionId, request_id: active.requestId,
                    task_id: task.task_id, epoch: task.epoch, revision: task.revision, grant, stream: true}),
            });
            if (!isCurrentActiveRequest(active)) return;
            const terminal = await readEventStream(response, event => {
                if (!isCurrentActiveRequest(active) || (event.request_id && String(event.request_id) !== active.requestId)) return;
                active.turnId = active.turnId || String(event.turn_id || '');
                applyEvent(turn, event);
            });
            if (!isCurrentActiveRequest(active)) return;
            if (!terminal) { startActiveObservation(active); return; }
            await reconcilePendingApprovals(active);
            if (!isCurrentActiveRequest(active)) return;
            startReceiptObservation(active);
            announce(responseStatus, turnNotice(turn.failed ? 'failed' : terminal.payload?.status));
        } catch (error) {
            if (!isCurrentActiveRequest(active)) return;
            if (Number.isInteger(error?.httpStatus) && error.httpStatus >= 400 && error.httpStatus < 500) {
                finalizeError(turn, error.message || '任务状态已变化，请刷新后核对。');
            } else startActiveObservation(active);
        } finally {
            if (activeRequest === active && !active.observing) {
                activeRequest = null;
                clearActiveObservation(active);
                setBusy(false);
                refreshSessions({quiet: true});
            }
        }
    }

    async function sendQuery(text, actionKey = '') {
        const message = text.trim();
        if (!message || !canSendQuery()) return;
        if (magnetCheck) {
            if (!actionKey && magnetCheck.message === message) magnetCheck.sendToChat = true;
            return;
        }
        if (!actionKey) {
            const magnet = standaloneMagnet(message);
            if (magnet && !replyDraft) {
                openMagnetCard(magnet);
                return;
            }
            if (MAGNET_TEXT.test(message)) {
                if (!magnet && !quotedMagnet(message)) {
                    await routeMagnet(message, {sendToChat: true});
                    return;
                }
            } else if (!replyDraft) {
                const shareUrl = guangyaShareLink(message);
                if (shareUrl) {
                    clearPrompt();
                    void createShareCard(shareUrl);
                    return;
                }
            }
        }
        await sendChatQuery(message, actionKey);
    }

    async function sendChatQuery(message, actionKey = '') {
        clearReceiptObserverForNewRequest();
        const replyTo = actionKey ? '' : replyDraft;
        const candidateRef = replyTo ? replyCandidateRef : '';
        ++sessionLoadGeneration;
        appendUser(message, {replyTo, at: Math.floor(Date.now() / 1000)});
        if (replyTo) setReply('');
        const turn = createAssistantTurn();
        turn.requestMessage = message;
        turn.requestReplyTo = replyTo;
        turn.requestReplyCandidateRef = candidateRef;
        turn.boundSelection = Boolean(actionKey);
        if (actionKey) resizePrompt();
        else clearPrompt();
        scrollToBottom(true);
        rememberSession(sessionId);
        const targetSessionId = sessionId;
        const controller = new AbortController();
        const requestId = createId('rq');
        const active = {
            controller, requestId, turn, sessionId: targetSessionId,
            sessionGeneration: sessionLoadGeneration, kind: 'query', turnId: '',
            pollTimer: null, observerController: null, observing: false,
            protected: false, cancelAccepted: false,
        };
        activeRequest = active;
        setBusy(true);
        announce(responseStatus, 'Media Agent 正在处理请求');
        try {
            const response = await queryRequest(message, requestId, controller.signal, null, targetSessionId, actionKey, replyTo, candidateRef);
            if (!isCurrentActiveRequest(active)) return;
            const terminalEvent = await readEventStream(response, (event) => {
                if (!isCurrentActiveRequest(active)) return;
                if (event.request_id && String(event.request_id) !== active.requestId) return;
                active.turnId = active.turnId || String(event.turn_id || '');
                if (active.cancelAccepted && isTerminalEvent(event)) return;
                applyEvent(turn, event);
            });
            if (!isCurrentActiveRequest(active)) return;
            if (!terminalEvent || active.cancelAccepted) {
                startActiveObservation(active);
                return;
            }
            await reconcilePendingApprovals(active);
            if (!isCurrentActiveRequest(active)) return;
            announce(responseStatus, turnNotice(turn.failed ? (turn.cancelled ? 'cancelled' : 'failed') : terminalEvent.payload?.status));
            startReceiptObservation(active);
            refreshSessions({quiet: true});
        } catch (error) {
            if (!isCurrentActiveRequest(active)) return;
            if (Number.isInteger(error?.httpStatus) && error.httpStatus >= 400 && error.httpStatus < 500) {
                finalizeError(turn, streamFailureMessage(turn, error));
                announce(responseStatus, '请求未执行，请核对状态');
                if (actionKey && error.httpStatus === 409) refreshNextActions();
            } else startActiveObservation(active);
        } finally {
            if (activeRequest === active && !active.observing) {
                activeRequest = null;
                clearActiveObservation(active);
                setBusy(false);
                resizePrompt();
                refreshSessions({quiet: true});
            }
        }
    }

    async function stopSessionTasks() {
        if (initialRestore || sessionStopOwners.has(sessionId)) return;
        const owner = {sessionId, sessionGeneration: sessionLoadGeneration};
        sessionStopOwners.set(owner.sessionId, owner);
        const active = activeRequest;
        syncSend();
        const payload = await fetchJSON('/api/agent/session/stop', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({session_id: owner.sessionId}),
        }).catch(() => null);
        if (sessionStopOwners.get(owner.sessionId) === owner) sessionStopOwners.delete(owner.sessionId);
        if (owner.sessionId === sessionId) syncSend();
        if (!isCurrentSessionOwner(owner)) return;
        const message = SESSION_STOP_MESSAGES[payload?.status] || SESSION_STOP_MESSAGES.stop_unconfirmed;
        announce(responseStatus, message);
        window.showToast?.(message, payload?.stopped === true ? 'success' : 'warning', 6500);
        if (!payload) return;
        // 只撤销尚未进入执行轮次的失败确认恢复；已确认写入继续观察终态回执。
        if (isCurrentActiveRequest(active) && active.kind === 'confirm' && !active.receiptOnly
            && active.turn?.failed && !active.turnId && payload.model_turn === 'not_running'
            && ['revoked', 'cleared'].includes(payload.confirmation)) {
            invalidateActiveRequest();
            setBusy(false);
        }
        if (isCurrentActiveRequest(active)) active.cancelNotice = message;
        if (isCurrentActiveRequest(active) && !active.receiptOnly
            && ['stop_requested', 'already_cancelling'].includes(payload.model_turn)) {
            active.cancelAccepted = true;
            setBusy(true);
        }
        await loadSession(owner.sessionId, {closeHistory: false, preserveScroll: true});
        if (isCurrentActiveRequest(active) && !active.receiptOnly && !active.observing) startActiveObservation(active);
    }

    async function explainEffect(button) {
        if (busy) return;
        const card = button.closest('.agent-confirmation-card');
        const planId = button.dataset.effectExplain || '';
        if (!card || !planId) return;
        if (card.querySelector('[data-explanation-input]')) {
            card.querySelector('[data-explanation-input]').focus();
            return;
        }
        const form = element('div', 'agent-explanation-form');
        const input = element('textarea', 'agent-explanation-input');
        input.dataset.explanationInput = '';
        input.maxLength = 12000;
        input.placeholder = '只解释本计划，不执行或修改。请输入问题';
        input.setAttribute('aria-label', '解释问题');
        const send = element('button', '', '发送解释问题');
        const stop = element('button', '', '停止这次解释（不取消计划）');
        send.type = stop.type = 'button';
        stop.hidden = true;
        form.append(input, send, stop);
        card.append(form);
        input.focus();
        send.addEventListener('click', async () => {
            const message = input.value.trim();
            if (!message || busy) return;
            const target = sessionId;
            const generation = sessionLoadGeneration;
            const requestId = createId('explain');
            card.querySelectorAll('button').forEach(item => { item.disabled = true; });
            stop.hidden = false;
            stop.disabled = false;
            setBusy(true);
            stop.onclick = async () => {
                stop.disabled = true;
                await fetchJSON('/api/agent/query/cancel', {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({session_id: target, request_id: requestId})});
            };
            try {
                await fetchJSON('/api/agent/actions/explain', {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({session_id: target, plan_id: planId, message, request_id: requestId, stream: false})});
            } catch (error) {
                announce(responseStatus, error.message || '解释连接中断；正在恢复原计划');
            } finally {
                if (sessionId === target && sessionLoadGeneration === generation) {
                    setBusy(false);
                    await loadSession(target, {closeHistory: false, preserveScroll: true});
                }
            }
        });
    }

    async function confirmEffect(button) {
        if (busy || button.disabled) return;
        const card = button.closest('.agent-confirmation-card');
        const planId = button.dataset.effectConfirm || '';
        if (!card || !planId || approvalCooling(card)) return;
        const turn = approvalTurnForCard(card);
        if (!turn || turn.completedPlanIds?.has(String(planId))) return;
        clearReceiptObserverForNewRequest();
        const controls = [...card.querySelectorAll('button, input, select, textarea')].map(item => [item, item.disabled]);
        const actions = card.querySelector('.agent-confirmation-actions');
        const originalActions = [...actions.childNodes];
        controls.forEach(([item]) => { item.disabled = true; });
        turn.activePlanId = planId;
        turn.confirmationRequested = true;
        turn.startedAt = Date.now();
        turn.finishedAt = null;
        restoreTurnFromApproval(turn, card);
        setTurnStatus(turn, '正在执行已确认计划');
        showExecutingApproval(card);
        const targetSessionId = sessionId;
        const controller = new AbortController();
        const requestId = createId('confirm');
        const active = {
            controller, requestId, turn, sessionId: targetSessionId,
            sessionGeneration: sessionLoadGeneration, kind: 'confirm', pendingCard: card,
            turnId: '', pollTimer: null, observerController: null, observing: false,
            protected: false, cancelAccepted: false,
        };
        ++sessionSnapshotRequest;
        activeRequest = active;
        setBusy(true);
        announce(responseStatus, 'Media Agent 正在执行已确认计划');
        const limitedBeforeExecution = event => event.type === 'turn.failed' && event.request_id === requestId
            && isConfirmationWait(event.payload?.confirmation_retry, planId);
        try {
            const response = await fetch('/api/agent/actions/confirm', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({plan_id: planId, session_id: targetSessionId, request_id: requestId, stream: true}),
                signal: controller.signal,
            });
            if (!isCurrentActiveRequest(active)) return;
            const terminalEvent = await readEventStream(response, event => {
                if (!isCurrentActiveRequest(active)) return;
                if (event.request_id && String(event.request_id) !== active.requestId) return;
                active.turnId = active.turnId || String(event.turn_id || '');
                if (active.cancelAccepted && isTerminalEvent(event)) return;
                if (!limitedBeforeExecution(event)) applyEvent(turn, event);
            });
            if (!isCurrentActiveRequest(active)) return;
            if (!terminalEvent || active.cancelAccepted) {
                startActiveObservation(active);
                return;
            }
            if (limitedBeforeExecution(terminalEvent) && card.isConnected && !card.classList.contains('is-expired')) {
                actions.replaceChildren(...originalActions);
                controls.forEach(([item, disabled]) => { item.disabled = disabled; });
                cancelTurnMarkdownRender(turn);
                if (turn.processView) {
                    card.before(turn.processView);
                    turn.processView.hidden = !turn.activities?.size;
                }
                if (turn.card !== card) turn.card.remove();
                Object.assign(turn, {card, approvalNode: card, approvalContainer: null, confirmationRequested: false, finishedAt: Date.now()});
                turn.item?.classList.add('is-confirmation');
                setTurnStatus(turn, '等待确认', 'circle-pause');
                renderConfirmationWait(card, terminalEvent.payload.confirmation_retry);
                announce(responseStatus, card.querySelector('.agent-confirmation-preflight span').textContent);
                return;
            }
            if (terminalEvent.type === 'turn.failed' && terminalEvent.request_id === requestId
                && ['confirmation_invalid', 'confirmation_stale'].includes(terminalEvent.payload?.code)) {
                await reconcilePendingApprovals(active, {replacementFor: planId});
                if (!isCurrentActiveRequest(active)) return;
            }
            announce(responseStatus, turnNotice(turn.failed ? (turn.cancelled ? 'cancelled' : 'failed') : terminalEvent.payload?.status));
            startReceiptObservation(active);
            refreshSessions({quiet: true});
        } catch (error) {
            if (!isCurrentActiveRequest(active)) return;
            if (Number.isInteger(error?.httpStatus) && error.httpStatus >= 400 && error.httpStatus < 500) {
                finalizeError(turn, streamFailureMessage(turn, error));
                announce(responseStatus, error.message || '执行未完成，请核对状态');
                if (error.httpStatus === 429 && await reconcilePendingApprovals(active) && isCurrentActiveRequest(active)) {
                    finalizeError(turn, `${error.message}\n\n已核实本计划尚未执行，仍待确认。请稍后手动重试或取消，不会自动提交。`);
                }
            } else startActiveObservation(active);
        } finally {
            if (activeRequest === active && !active.observing) {
                activeRequest = null;
                clearActiveObservation(active);
                setBusy(false);
                refreshSessions({quiet: true});
            }
        }
    }

    function currentApprovalDiscard(planId) {
        const action = approvalDiscards.get(planId);
        return !viewingChannel && action?.sessionId === sessionId ? action : null;
    }

    async function cancelEffect(button) {
        if (busy) return;
        const card = button.closest('.agent-confirmation-card');
        const planId = button.dataset.effectCancel || '';
        if (!card || !planId || currentApprovalDiscard(planId)) return;
        const action = {sessionId, settled: false};
        approvalDiscards.set(planId, action);
        clearReceiptObserverForNewRequest();
        card.querySelectorAll('button, input, select, textarea').forEach(control => { control.disabled = true; });
        const currentCards = () => currentApprovalDiscard(planId) === action
            ? transcript.querySelectorAll(`.agent-confirmation-card[data-plan-id="${CSS.escape(planId)}"]`) : [];
        try {
            const payload = await fetchJSON('/api/agent/actions/confirm/discard', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({plan_id: planId, session_id: action.sessionId, request_id: createId('cancel')}),
            });
            if (typeof payload.discarded !== 'boolean') throw new Error('取消回执无效');
            action.settled = true;
            currentCards().forEach(visible => replaceApprovalWithResult(
                visible,
                payload.discarded ? '本次计划已取消，没有执行任何写操作。' : '该确认已过期或已处理。',
                {cancelled: payload.discarded, inactive: !payload.discarded},
            ));
            if (payload.discarded && currentApprovalDiscard(planId) === action) {
                clearTaskRecovery();
                void loadTaskRecovery();
            }
        } catch (_) {
            currentCards().forEach(visible => {
                visible.querySelector('.agent-confirmation-status')?.append(element('p', 'agent-confirmation-copy', '取消状态尚未确认，请刷新会话核对。'));
            });
            if (approvalDiscards.get(planId) === action) approvalDiscards.delete(planId);
        } finally {
            refreshSessions({quiet: true});
        }
    }

    function sessionTime(value) {
        const numeric = Number(value);
        const date = Number.isFinite(numeric) ? new Date(numeric * 1000) : new Date(value);
        if (Number.isNaN(date.getTime())) return '';
        return new Intl.DateTimeFormat('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'}).format(date);
    }

    // 会话栏的相对时间：一小时内“N分”，一天内“N时”，更早显示日期。
    function relativeTime(value) {
        const seconds = Number(value);
        if (!Number.isFinite(seconds) || seconds <= 0) return '';
        const elapsed = Math.max(0, Date.now() / 1000 - seconds);
        if (elapsed < 60) return '刚刚';
        if (elapsed < 3600) return `${Math.floor(elapsed / 60)}分`;
        if (elapsed < 86400) return `${Math.floor(elapsed / 3600)}时`;
        const date = new Date(seconds * 1000);
        return new Intl.DateTimeFormat('zh-CN', {
            ...(date.getFullYear() === new Date().getFullYear() ? {} : {year: 'numeric'}), month: 'numeric', day: 'numeric',
        }).format(date);
    }

    // 每行一个“…”按钮与就地弹出的操作菜单；按钮上的 data-*-<动作> 沿用原有点击处理。
    function rowMenu(id, actions, scope) {
        const more = element('button', 'agent-row-more');
        more.type = 'button';
        more.dataset[`${scope}More`] = id;
        more.setAttribute('aria-haspopup', 'menu');
        more.setAttribute('aria-expanded', 'false');
        more.append(icon('ellipsis'));
        const menu = element('div', 'agent-row-menu');
        menu.setAttribute('role', 'menu');
        menu.setAttribute('popover', 'manual');
        menu.hidden = true;
        for (const [name, mark, label] of actions) {
            const button = element('button', `agent-row-menu-item${name === 'delete' ? ' is-danger' : ''}`);
            button.type = 'button';
            button.setAttribute('role', 'menuitem');
            button.dataset[`${scope}${name[0].toUpperCase()}${name.slice(1)}`] = id;
            button.append(icon(mark), element('span', '', label));
            menu.append(button);
        }
        return {more, menu};
    }

    function closeRowMenus(except = null) {
        document.querySelectorAll('.agent-row-menu:not([hidden])').forEach(menu => {
            if (menu === except) return;
            if (menu.matches(':popover-open')) menu.hidePopover();
            menu.hidden = true;
            menu.parentElement?.querySelector('.agent-row-more')?.setAttribute('aria-expanded', 'false');
            menu.parentElement?.classList.remove('is-menu-open');
        });
    }

    function toggleRowMenu(button) {
        const menu = button.parentElement?.querySelector('.agent-row-menu');
        if (!menu) return;
        const open = menu.hidden;
        closeRowMenus(open ? menu : null);
        if (!open) return;
        menu.hidden = false;
        // 页面上层浮窗不会被会话列表或手机抽屉的滚动容器裁切。
        if (typeof menu.showPopover === 'function') menu.showPopover();
        button.setAttribute('aria-expanded', 'true');
        button.parentElement.classList.add('is-menu-open');
        positionRowMenu(menu);
        menu.querySelector('button')?.focus({preventScroll: true});
    }

    function positionRowMenu(menu) {
        const button = menu.parentElement?.querySelector('.agent-row-more');
        if (!button) return;
        const anchor = button.getBoundingClientRect();
        const box = menu.getBoundingClientRect();
        const left = Math.max(8, Math.min(anchor.right - box.width, window.innerWidth - box.width - 8));
        const top = anchor.bottom + box.height + 8 <= window.innerHeight
            ? anchor.bottom + 4 : Math.max(8, anchor.top - box.height - 4);
        menu.style.left = `${left}px`;
        menu.style.top = `${top}px`;
    }

    function renderSessionList(items) {
        sessionItems = (Array.isArray(items) ? items : []).filter((item) => SESSION_RE.test(String(item?.session_id || ''))).slice(0, 100)
            .map((item) => ({...item, pinned: item.pinned === true}));
        if (!sessionList) return;
        syncMainChatButton();
        // 主要聊天固定在列表上方，旁聊列表只列其余会话。
        const sorted = sessionItems.filter(item => item.session_id !== mainSessionId).sort((a, b) => Number(b.pinned) - Number(a.pinned) ||
            (Number(b.updated_at) || 0) - (Number(a.updated_at) || 0));
        const existing = new Map([...sessionList.querySelectorAll('.agent-session-item')].map(row => [row.dataset.sessionId, row]));
        const ids = new Set(sorted.map(item => item.session_id));
        const scrollTop = sessionList.scrollTop;
        const focused = sessionList.contains(document.activeElement) ? document.activeElement : null;
        for (const [id, row] of existing) if (!ids.has(id)) row.remove();
        for (const item of sorted) {
            let row = existing.get(item.session_id);
            if (!row) {
                row = element('div', 'agent-session-item');
                row.dataset.sessionId = item.session_id;
                const open = element('button', 'agent-session-open');
                open.type = 'button';
                open.dataset.sessionOpen = item.session_id;
                open.append(element('strong', ''), element('small', 'agent-session-time'));
                const {more, menu} = rowMenu(item.session_id, [['pin', 'pin', '置顶'], ['rename', 'pencil', '重命名'], ['delete', 'trash-2', '删除']], 'session');
                row.append(open, more, menu);
                renderIcons(row);
            }
            const title = String(item.title || '新对话');
            const open = row.querySelector('.agent-session-open');
            open.querySelector('strong').textContent = title;
            open.querySelector('small').textContent = relativeTime(item.updated_at);
            open.title = title;
            row.classList.toggle('is-active', item.session_id === sessionId && !viewingChannel);
            row.classList.toggle('is-pinned', item.pinned);
            row.querySelector('[data-session-more]').setAttribute('aria-label', `更多操作：${title}`);
            const pin = row.querySelector('[data-session-pin]');
            pin.setAttribute('aria-pressed', String(item.pinned));
            pin.querySelector('span').textContent = item.pinned ? '取消置顶' : '置顶';
            sessionList.append(row);
        }
        let empty = sessionList.querySelector('.agent-session-empty');
        if (!sorted.length) {
            if (!empty) {
                empty = element('div', 'agent-session-empty');
                empty.append(icon('message-circle-dashed'), element('span', ''));
                sessionList.append(empty);
                renderIcons(empty);
            }
            empty.querySelector('span').textContent = '尚无旁聊';
        } else empty?.remove();
        sessionList.scrollTop = scrollTop;
        if (focused?.isConnected && !focused.closest('[hidden]') && document.activeElement !== focused) focused.focus({preventScroll: true});
    }

    function editSessionTitle(id) {
        if (sessionEdits.has(id)) return;
        const item = sessionItems.find(item => item.session_id === id);
        const row = [...sessionList.querySelectorAll('.agent-session-item')].find(row => row.dataset.sessionId === id);
        if (!item || !row || row.querySelector('form')) return;
        const form = element('form', 'agent-session-editor');
        const input = document.createElement('input');
        input.type = 'text';
        input.maxLength = 80;
        input.value = String(item.title || '');
        input.setAttribute('aria-label', '会话名称');
        const save = element('button', '', '保存');
        save.type = 'submit';
        const cancel = element('button', '', '取消');
        cancel.type = 'button';
        const close = () => {
            const restoreFocus = form.contains(document.activeElement) || document.activeElement === document.body;
            form.remove();
            row.classList.remove('is-editing');
            if (restoreFocus && historyRail?.open) row.querySelector('.agent-row-more')?.focus({preventScroll: true});
        };
        cancel.addEventListener('click', close);
        input.addEventListener('keydown', event => {
            if (event.key === 'Escape') { event.stopPropagation(); event.preventDefault(); close(); }
        });
        form.addEventListener('submit', async event => {
            event.preventDefault();
            const title = input.value.trim();
            if (!title) { announce(sessionStatus, '会话名称不能为空'); input.focus(); return; }
            if (await patchSession(id, {title})) close();
        });
        form.append(input, save, cancel);
        row.classList.add('is-editing');
        row.append(form);
        input.focus();
        input.select();
    }

    async function patchSession(id, values) {
        if (sessionEdits.has(id)) return false;
        sessionEdits.add(id);
        const row = [...sessionList.querySelectorAll('.agent-session-item')].find(row => row.dataset.sessionId === id);
        const controls = [...(row?.querySelectorAll('button,input') || [])];
        const focused = controls.includes(document.activeElement) ? document.activeElement : null;
        const selection = focused && typeof focused.selectionStart === 'number'
            ? [focused.selectionStart, focused.selectionEnd] : null;
        controls.forEach(control => { control.disabled = true; });
        try {
            const payload = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(id)}`, {
                method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values),
            });
            const updated = payload.session;
            if (!updated || updated.session_id !== id) throw new Error('会话更新结果无效，请刷新列表核验');
            sessionItems = sessionItems.map(item => item.session_id === id ? {...item, ...updated} : item);
            renderSessionList(sessionItems);
            announce(sessionStatus, '会话已更新');
            return true;
        } catch (error) {
            announce(sessionStatus, error?.message || '会话更新失败，请稍后重试');
            return false;
        } finally {
            sessionEdits.delete(id);
            controls.forEach(control => { control.disabled = false; });
            // disabled 会使键盘焦点落到 body；失败后恢复，但不抢走用户主动移到别处的焦点。
            if (focused?.isConnected && historyRail?.open &&
                (document.activeElement === document.body || document.activeElement === focused)) {
                const target = focused.closest('[hidden]') ? row?.querySelector('.agent-row-more') : focused;
                target?.focus({preventScroll: true});
                if (selection && typeof focused.setSelectionRange === 'function') focused.setSelectionRange(...selection);
            }
        }
    }

    const startActionIcons = new Map([
        ['review_downloads', 'download'], ['review_rss', 'rss'], ['review_organize', 'cloud'],
        ['review_strm', 'file-video'], ['review_local_media', 'folder-open'],
        ['review_download_verification', 'list-checks'], ['review_library_patrol', 'library'],
    ]);

    async function refreshNextActions() {
        if (!nextActions) return;
        nextActions.setAttribute('aria-busy', 'true');
        try {
            const payload = await fetchJSON('/api/agent/next-actions');
            const actions = (Array.isArray(payload.actions) ? payload.actions : []).filter(item =>
                typeof item?.title === 'string' && typeof item.prompt === 'string' && item.prompt.trim()).slice(0, 3);
            const nodes = [];
            for (const action of actions) {
                const title = action.title.slice(0, 80);
                const group = element('div', 'agent-start-group');
                group.setAttribute('role', 'group');
                group.setAttribute('aria-label', title);
                const button = element('button', 'agent-start-action');
                button.type = 'button';
                button.dataset.agentActionKey = String(action.id || '');
                button.dataset.agentActionTitle = title;
                button.setAttribute('aria-label', `只读检查：${title}`);
                button.disabled = busy || initialRestore || !button.dataset.agentActionKey;
                button.title = String(action.description || action.title).slice(0, 300);
                button.append(icon(startActionIcons.get(action.id) || 'scan-search'), element('span', '', title));
                const draft = element('button', 'agent-start-draft');
                draft.type = 'button';
                draft.dataset.agentDraft = clipText(action.prompt, promptLimit);
                draft.setAttribute('aria-label', `填入草稿：${title}`);
                draft.title = '填入草稿后修改，不立即执行';
                draft.append(icon('pencil'));
                group.append(button, draft);
                nodes.push(group);
            }
            nextActions.replaceChildren(...nodes);
            if (nextActionsStatus) nextActionsStatus.textContent = actions.length
                ? '快捷检查不会修改数据，点铅笔可先编辑草稿'
                : (payload.snapshot_status === 'unavailable' ? '待办暂时不可用，仍可直接提问' : '可以直接提问，也可以添加种子或磁力链接');
            renderIcons(nextActions);
        } catch (_) {
            nextActions.replaceChildren();
            if (nextActionsStatus) nextActionsStatus.textContent = '待办暂时不可用，仍可直接提问';
        } finally { nextActions.setAttribute('aria-busy', 'false'); }
    }

    async function refreshSessions({quiet = false, signal = null} = {}) {
        historyController?.abort();
        const controller = new AbortController();
        historyController = controller;
        const abort = () => controller.abort();
        if (signal?.aborted) controller.abort();
        else signal?.addEventListener('abort', abort, {once: true});
        if (!quiet) sessionList?.setAttribute('aria-busy', 'true');
        try {
            const payload = await fetchJSON('/api/agent/sessions', {signal: controller.signal});
            if (!Array.isArray(payload?.sessions)) throw new Error('会话列表响应无效');
            if (historyController !== controller) return;
            configureDraftScope(payload.draft_scope);
            if (SESSION_RE.test(String(payload.main_session_id || ''))) mainSessionId = payload.main_session_id;
            renderSessionList(payload.sessions || []);
            refreshChannels();
            // 常驻会话栏的静默刷新不留可见提示，只在用户主动打开时播报。
            if (!quiet) announce(sessionStatus, '会话列表已更新');
            return payload;
        } catch (error) {
            if (error?.name !== 'AbortError' && !quiet) announce(sessionStatus, '会话列表加载失败');
            return null;
        } finally {
            signal?.removeEventListener('abort', abort);
            if (historyController === controller) {
                historyController = null;
                sessionList?.setAttribute('aria-busy', 'false');
            }
        }
    }

    function renderRecoveredApproval(approval, {scroll = true, before = null} = {}) {
        if (!approval?.plan_id) return null;
        const view = appendMessage('assistant', {recovered: true, scroll, before});
        const card = buildApproval(approval);
        view.body.append(card);
        const turn = approvalTurnForCard(card);
        turn.item = view.item;
        if (Array.isArray(approval.activities)) approval.activities.slice(-MAX_TURN_ACTIVITIES).forEach(activity => updateTurnActivity(turn, activity));
        if (turn.activities?.size) setTurnStatus(turn, '等待确认', 'circle-pause');
        return card;
    }

    function renderSessionSnapshot(payload, {active = null, terminalTurn = null, preserveScroll = false} = {}) {
        renderScopedTrust(payload.scoped_trust);
        renderTaskSnapshot(payload.task);
        void loadTaskRecovery();
        const previousFollow = followOutput;
        const previousScrollTop = transcript?.scrollTop || 0;
        const focusedDraft = preserveScroll
            ? [...downloadCards.keys()].find(node => node.contains(document.activeElement))
            : null;
        const draftTop = focusedDraft?.getBoundingClientRect().top;
        const processStates = new Map();
        if (preserveScroll) {
            transcript?.querySelectorAll('.agent-process-view').forEach(view => {
                const process = view.querySelector('.agent-process');
                if (!process) return;
                const state = {expanded: !process.hidden, scrollTop: process.scrollTop,
                    focused: document.activeElement === view.querySelector('.agent-process-toggle'),
                    reasoning: new Set([...process.querySelectorAll('.agent-reasoning-toggle[aria-expanded="true"]')]
                        .map(toggle => toggle.closest('.agent-process-item').dataset.activityKey))};
                process.querySelectorAll('.agent-process-item').forEach(item => processStates.set(item.dataset.activityKey, state));
            });
        }
        expireCandidateCards();
        for (const node of [...(transcript?.children || [])]) {
            if (!downloadCards.has(node)) node.remove();
        }
        const placement = {recovered: true, scroll: !preserveScroll, before: transcript?.firstElementChild ?? null};
        lastUserAt = 0;
        const candidateGroups = new Map();
        for (const message of payload.messages || []) {
            if (message.role === 'user') appendUser(String(message.content || ''), {...placement, replyTo: String(message.reply_to || ''), at: Number(message.at) || 0});
            else if (message.role === 'assistant') {
                const folded = message.candidate_result_ref === payload.candidate_view?.ref && payload.candidate_view?.last_result;
                const content = folded ? String(message.candidate_followup || '') : String(message.content || '');
                if (folded && !content) continue;
                const turn = createAssistantTurn(placement);
                if (message.candidate_ref) turn.item.dataset.replyCandidateRef = message.candidate_ref;
                if (Array.isArray(message.activities)) message.activities.slice(-MAX_TURN_ACTIVITIES).forEach(activity => updateTurnActivity(turn, activity));
                finalizeAnswer(turn, content);
                if (message.candidate_view) {
                    const group = renderCandidateView(turn, message.candidate_view);
                    if (group) candidateGroups.set(String(message.candidate_view.ref || ''), group);
                }
            }
        }

        const candidateRef = String(payload.candidate_view?.ref || '');
        const candidateGroup = candidateRef ? candidateGroups.get(candidateRef) : null;

        let pendingCard = null;
        let waitingForConfirmation = false;
        if (payload.pending_approval && !currentApprovalDiscard(payload.pending_approval.plan_id)?.settled) {
            const approval = {...payload.pending_approval, scoped_trust: payload.scoped_trust};
            waitingForConfirmation = isConfirmationWait(terminalTurn?.confirmation_retry, approval.plan_id);
            const data = approval.preview?.data;
            if (candidateGroup && data?.source_type === 'resource_candidates') {
                pendingCard = buildApproval(approval);
                candidateGroup._candidateState.output.append(pendingCard);
            } else pendingCard = renderRecoveredApproval(approval, placement);
        }

        if (active && isCurrentActiveRequest(active) && payload.active_turn && sameActiveTurn(payload.active_turn, active)) {
            active.turnId = active.turnId || String(payload.active_turn.turn_id || '');
            active.kernelGeneration = active.kernelGeneration ?? payload.active_turn.generation;
            active.pendingCard = pendingCard;
            const started = payload.active_turn.events?.find(event => event.type === 'turn.started'
                && sameActiveTurn(event, active));
            const candidatePreview = started?.payload?.kind === 'candidate_preview';
            active.candidateGroup = candidatePreview ? candidateGroup : null;
            if (pendingCard) {
                // 服务端仍返回pending_approval即尚未消费，不能伪装成已经确认。
                active.kind = 'pending_approval';
                active.turn = approvalTurnForCard(pendingCard);
                active.turn.activePlanId = pendingCard.dataset.planId || '';
                prepareActiveStatus(active, activeProgressText(payload.active_turn, active));
                active.statusNode.dataset.agentActiveStatus = 'true';
            } else if (candidatePreview && candidateGroup) {
                active.kind = 'candidate_preview';
                active.statusNode = null;
                prepareActiveStatus(active, activeProgressText(payload.active_turn, active));
            } else {
                active.kind = active.kind || 'query';
                const turn = createAssistantTurn(placement);
                turn.boundSelection = false;
                const userMessage = [...(payload.messages || [])].reverse().find(message => message.role === 'user');
                turn.requestMessage = userMessage?.content || '';
                turn.requestReplyTo = userMessage?.reply_to || '';
                turn.requestReplyCandidateRef = userMessage?.reply_candidate_ref || '';
                active.turn = turn;
                prepareActiveStatus(active, activeProgressText(payload.active_turn, active));
            }
            updateActiveProgress(active, payload.active_turn);
        }

        if (terminalTurn && !waitingForConfirmation && ['failed', 'cancelled', 'interrupted'].includes(terminalTurn.status)) {
            const existingAnswer = [...(payload.messages || [])].reverse().find(message => message.role === 'assistant')?.content;
            const message = String(terminalTurn.message || (terminalTurn.status === 'cancelled'
                ? '本轮处理已停止。' : '任务未能完成，请核对会话状态。'));
            if (!existingAnswer || String(existingAnswer).trim() !== message.trim()) {
                const turn = createAssistantTurn(placement);
                turn.boundSelection = active?.kind === 'candidate_preview';
                turn.requestMessage = active?.turn?.requestMessage || '';
                turn.requestReplyTo = active?.turn?.requestReplyTo || '';
                turn.requestReplyCandidateRef = active?.turn?.requestReplyCandidateRef || '';
                turn.confirmationRequested = active?.kind === 'confirm';
                const failureMessage = terminalTurn.status === 'failed' && message === '本轮未能完成'
                    ? '当前会话摘要未提供具体失败原因。可查看日志定位；涉及文件变更时，请先核对结果。'
                    : message;
                finalizeError(turn, failureMessage, {cancelled: terminalTurn.status === 'cancelled'});
            }
        }

        expireCandidateCards(candidateGroup || null);
        syncCandidateButtons();
        transcript?.querySelectorAll('.agent-process-view').forEach(view => {
            const process = view.querySelector('.agent-process');
            const state = [...view.querySelectorAll('.agent-process-item')].map(item => processStates.get(item.dataset.activityKey)).find(Boolean);
            if (!process || !state) return;
            setProcessExpanded(view, state.expanded);
            process.querySelectorAll('.agent-reasoning-toggle:not([hidden])').forEach(toggle => {
                if (state.reasoning.has(toggle.closest('.agent-process-item').dataset.activityKey)) setReasoningExpanded(toggle, true);
            });
            process.scrollTop = state.scrollTop;
            if (state.focused) view.querySelector('.agent-process-toggle').focus({preventScroll: true});
        });
        followOutput = preserveScroll ? previousFollow : true;
        if (focusedDraft?.isConnected) {
            transcript.scrollTop += focusedDraft.getBoundingClientRect().top - draftTop;
            syncScrollPill();
        } else if (followOutput && ![...processStates.values()].some(state => state.expanded)) scrollToBottom(true);
        else if (transcript) {
            transcript.scrollTop = previousScrollTop;
            syncScrollPill(true);
        }
        setConsoleEmpty(!transcript?.childElementCount);
        return {candidateGroup, pendingCard};
    }

    function leaveSessionView() {
        saveDraft();
        setReply('');
        clearTaskSnapshot();
        clearTaskRecovery();
        invalidateActiveRequest();
        clearDownloadCards();
        pendingSessionEffects = false;
        return ++sessionLoadGeneration;
    }

    async function loadSession(targetId, {closeHistory = true, startup = false, signal = null, preserveScroll = false} = {}) {
        if (!SESSION_RE.test(targetId)) return false;
        if (!startup) stopInitialRestore();
        const switching = targetId !== sessionId || Boolean(viewingChannel);
        const navigation = closeHistory || switching ? ++sessionNavigationGeneration : null;
        if (!switching && activeRequest?.receiptOnly && activeRequest.sessionId === targetId) {
            invalidateActiveRequest();
        }
        const active = !switching && activeRequest?.sessionId === targetId ? activeRequest : null;
        const snapshotRequest = !active && !switching ? ++sessionSnapshotRequest : null;
        const cardAction = !switching && busyOwner;
        let generation = sessionLoadGeneration;
        const latest = () => (navigation === null || navigation === sessionNavigationGeneration)
            && (switching || (generation === sessionLoadGeneration && (!active || isCurrentActiveRequest(active))));
        try {
            const payload = await fetchJSON(`/api/agent/sessions/${encodeURIComponent(targetId)}`, {signal});
            if (payload?.session_id !== targetId || !Array.isArray(payload?.messages)) throw new Error('会话内容响应无效');
            if (!latest() || configureDraftScope(payload.draft_scope) || !latest()) return false;
            // 同会话读取可能早于改卡或预授权提交，保留仍由该操作持有的视图。
            if (snapshotRequest !== null && (cardAction || snapshotRequest !== sessionSnapshotRequest || activeRequest)) {
                if (closeHistory) closeHistoryRail();
                return true;
            }
            if (switching) {
                generation = leaveSessionView();
                rememberSession(targetId);
                restoreDraft();
            } else if (!active) generation = ++sessionLoadGeneration;
            if (viewingChannel) setChannelMode('');
            const hasPendingEffects = updatePendingSessionEffects(payload);
            if (!hasPendingEffects) receiptObservationWindows.delete(targetId);
            if (active) {
                renderTaskSnapshot(payload.task);
                const lastTurn = payload.last_turn;
                if (sameActiveTurn(lastTurn, active)) {
                    finishObservedTurn(active, payload, lastTurn);
                } else if (payload.active_turn && sameActiveTurn(payload.active_turn, active)) {
                    if (payload.active_turn.status === 'cancelling') active.cancellationObserved = true;
                    updateActiveProgress(active, payload.active_turn);
                }
            } else {
                const lastTurn = payload.last_turn;
                const terminalTurn = lastTurn
                    && lastTurn.status !== 'completed'
                    && String(lastTurn.request_id || '').trim()
                    && String(lastTurn.turn_id || '').trim()
                    ? lastTurn : null;
                const recovered = payload.active_turn ? {
                    controller: new AbortController(),
                    requestId: String(payload.active_turn.request_id || ''),
                    turnId: String(payload.active_turn.turn_id || ''),
                    kernelGeneration: payload.active_turn.generation,
                    sessionId: targetId,
                    sessionGeneration: generation,
                    kind: '',
                    protected: payload.active_turn.protected === true,
                    cancelAccepted: payload.active_turn.status === 'cancelling',
                    pollTimer: null,
                    observerController: null,
                    observing: true,
                } : hasPendingEffects ? {
                    controller: new AbortController(),
                    requestId: String(payload.last_turn?.request_id || ''),
                    turnId: String(payload.last_turn?.turn_id || ''),
                    sessionId: targetId,
                    sessionGeneration: generation,
                    pollTimer: null,
                    observerController: null,
                    observing: true,
                    receiptOnly: true,
                } : null;
                if (recovered) activeRequest = recovered;
                const recoveredTurn = recovered && !recovered.receiptOnly ? recovered : null;
                renderSessionSnapshot(payload, {active: recoveredTurn, terminalTurn: recoveredTurn ? null : terminalTurn, preserveScroll});
                if (recovered?.receiptOnly) startReceiptObservation(recovered, payload);
                else if (recovered) scheduleActiveObservation(recovered);
                else setBusy(false);
            }
            if (closeHistory) closeHistoryRail();
            if (!startup) refreshSessions({quiet: true});
            return true;
        } catch (error) {
            if (latest()) announce(sessionStatus, error?.message || '会话加载失败');
            return false;
        }
    }

    async function deleteSession(targetId) {
        if (busy || !SESSION_RE.test(targetId)) return;
        try {
            await fetchJSON(`/api/agent/sessions/${encodeURIComponent(targetId)}`, {method: 'DELETE'});
            removeDraft(targetId);
            if (targetId === sessionId) {
                promptInput.value = '';
                openMainChat();
            }
            await refreshSessions();
        } catch (error) {
            announce(sessionStatus, error?.message || '会话删除失败');
        }
    }

    function syncMainChatButton() {
        if (!mainChatButton) return;
        mainChatButton.disabled = !mainSessionId;
        const main = sessionItems.find(item => item.session_id === mainSessionId);
        const time = mainChatButton.querySelector('.agent-session-time');
        if (time) time.textContent = relativeTime(main?.updated_at);
        const active = Boolean(mainSessionId) && sessionId === mainSessionId && !viewingChannel;
        mainChatButton.classList.toggle('is-active', active);
        mainChatButton.setAttribute('aria-current', active ? 'page' : 'false');
    }

    function openMainChat() {
        if (!mainSessionId) {
            startNewSession();
            return;
        }
        if (mainSessionId === sessionId && !viewingChannel && activeRequest) {
            ++sessionNavigationGeneration;
            closeHistoryRail();
            return;
        }
        loadSession(mainSessionId);
    }

    function readGroupState() {
        try { return JSON.parse(localStorage.getItem(GROUP_KEY) || '{}') || {}; } catch (_) { return {}; }
    }

    function applyGroupState() {
        const collapsed = readGroupState();
        document.querySelectorAll('[data-group-toggle]').forEach(button => {
            const closed = collapsed[button.dataset.groupToggle] === true;
            button.setAttribute('aria-expanded', String(!closed));
            const list = document.getElementById(button.getAttribute('aria-controls') || '');
            if (list) list.hidden = closed;
        });
    }

    function toggleGroup(name) {
        const collapsed = readGroupState();
        collapsed[name] = collapsed[name] !== true;
        try { localStorage.setItem(GROUP_KEY, JSON.stringify(collapsed)); } catch (_) { /* 仅本浏览器记忆折叠状态 */ }
        applyGroupState();
    }

    let searchGeneration = 0;

    async function runSearch() {
        const query = String(sessionSearch?.value || '').trim();
        const generation = ++searchGeneration;
        if (!searchResults || !railBrowse) return;
        if (!query) {
            searchResults.hidden = true;
            searchResults.replaceChildren();
            railBrowse.hidden = false;
            return;
        }
        railBrowse.hidden = true;
        searchResults.hidden = false;
        searchResults.setAttribute('aria-busy', 'true');
        try {
            const payload = await fetchJSON(`/api/agent/search?q=${encodeURIComponent(query.slice(0, 80))}`);
            if (generation !== searchGeneration) return;
            const results = Array.isArray(payload?.results) ? payload.results : [];
            searchResults.replaceChildren(...results.map(item => {
                const button = element('button', 'agent-search-result');
                button.type = 'button';
                if (item.kind === 'channel') button.dataset.searchChannel = String(item.key || '');
                else button.dataset.searchSession = String(item.session_id || '');
                const snippet = element('p', '');
                snippet.append(document.createTextNode(String(item.before || '')),
                    element('mark', '', String(item.match || '')), document.createTextNode(String(item.after || '')));
                const place = item.kind === 'main' ? '主要聊天' : item.kind === 'channel' ? `Telegram · ${item.title || ''}` : String(item.title || '旁聊');
                button.append(snippet, element('small', '', [sessionTime(item.updated_at), place].filter(Boolean).join(' · ')));
                return button;
            }));
            if (!results.length) searchResults.append(element('p', 'agent-search-empty', `没有找到包含“${query}”的消息`));
        } catch (error) {
            if (generation !== searchGeneration) return;
            searchResults.replaceChildren(element('p', 'agent-search-empty', error?.message || '搜索暂不可用'));
        } finally {
            if (generation === searchGeneration) searchResults.setAttribute('aria-busy', 'false');
        }
    }

    async function deleteChannel(key) {
        try {
            await fetchJSON(`/api/agent/channels/${encodeURIComponent(key)}`, {method: 'DELETE'});
            if (viewingChannel === key) openMainChat();
            await refreshChannels();
        } catch (error) {
            announce(sessionStatus, error?.message || '渠道会话删除失败');
        }
    }

    function renderChannelList(items) {
        if (!channelList || !channelSection) return;
        channelList.replaceChildren(...items.map(item => {
            const open = element('button', 'agent-channel-open');
            open.type = 'button';
            open.dataset.channelOpen = item.key;
            open.classList.toggle('is-active', item.key === viewingChannel);
            open.setAttribute('aria-current', item.key === viewingChannel ? 'page' : 'false');
            const label = element('span', '');
            const title = String(item.title || 'Telegram');
            label.append(element('strong', '', title), element('small', 'agent-session-time', relativeTime(item.updated_at)));
            open.append(icon('send'), label);
            open.title = title;
            const {more, menu} = rowMenu(item.key, [['delete', 'trash-2', '删除']], 'channel');
            more.setAttribute('aria-label', `更多操作：${title}`);
            const row = element('div', 'agent-channel-item');
            row.append(open, more, menu);
            return row;
        }));
        channelSection.hidden = !items.length;
        renderIcons(channelList);
    }

    async function refreshChannels() {
        try {
            const payload = await fetchJSON('/api/agent/channels');
            renderChannelList(Array.isArray(payload?.channels) ? payload.channels : []);
        } catch (_) {
            renderChannelList([]);
        }
    }

    function setChannelMode(key) {
        viewingChannel = key;
        if (key) clearTaskRecovery();
        consoleNode?.classList.toggle('is-channel', Boolean(key));
        if (composer) composer.hidden = Boolean(key);
        if (channelNotice) channelNotice.hidden = !key;
        channelList?.querySelectorAll('[data-channel-open]').forEach(button => {
            const active = button.dataset.channelOpen === key;
            button.classList.toggle('is-active', active);
            button.setAttribute('aria-current', active ? 'page' : 'false');
        });
        sessionList?.querySelectorAll('.agent-session-item').forEach(row => row.classList.toggle('is-active', !key && row.dataset.sessionId === sessionId));
        syncMainChatButton();
    }

    async function openChannel(key) {
        if (!key) return;
        stopInitialRestore();
        const navigation = ++sessionNavigationGeneration;
        try {
            const payload = await fetchJSON(`/api/agent/channels/${encodeURIComponent(key)}`);
            if (navigation !== sessionNavigationGeneration) return;
            leaveSessionView();
            setBusy(false);
            expireCandidateCards();
            setChannelMode(key);
            transcript?.replaceChildren();
            lastUserAt = 0;
            for (const message of payload?.messages || []) {
                if (message.role === 'user') appendUser(String(message.content || ''), {recovered: true, replyTo: String(message.reply_to || ''), at: Number(message.at) || 0});
                else if (message.role === 'assistant') finalizeAnswer(createAssistantTurn({recovered: true}), String(message.content || ''));
            }
            setConsoleEmpty(!transcript?.childElementCount);
            scrollToBottom(true);
            closeHistoryRail();
        } catch (error) {
            if (navigation === sessionNavigationGeneration) announce(sessionStatus, error?.message || '渠道会话加载失败');
        }
    }

    function startNewSession() {
        if (viewingChannel) setChannelMode('');
        stopInitialRestore();
        ++sessionNavigationGeneration;
        leaveSessionView();
        setBusy(false);
        expireCandidateCards();
        rememberSession(createId('session'));
        restoreDraft();
        followOutput = true;
        if (newRepliesButton) newRepliesButton.hidden = true;
        transcript?.replaceChildren();
        lastUserAt = 0;
        setConsoleEmpty(true);
        promptInput?.focus();
        closeHistoryRail();
        refreshSessions({quiet: true});
    }

    function syncRailMode() {
        if (!historyRail) return;
        if (railDocked?.matches) {
            if (historyRail.open && historyRail.matches(':modal')) historyRail.close();
            if (!historyRail.open) {
                if (typeof historyRail.show === 'function') historyRail.show();
                else historyRail.setAttribute('open', '');
            }
        } else if (historyRail.open && !historyRail.matches(':modal')) {
            historyRail.close();
        }
        historyButton?.setAttribute('aria-expanded', String(historyRail.open));
    }

    function openHistoryRail() {
        if (!historyRail) return;
        if (railDocked?.matches) {
            syncRailMode();
        } else if (typeof historyRail.showModal === 'function') {
            if (!historyRail.open) historyRail.showModal();
        } else {
            historyRail.setAttribute('open', '');
        }
        historyButton?.setAttribute('aria-expanded', 'true');
        document.getElementById('agent-session-heading')?.focus({preventScroll: true});
        // 初始恢复已经在加载列表，打开抽屉只观察它，不中止并替换其请求。
        if (!startupController) refreshSessions();
    }

    function closeHistoryRail() {
        if (!historyRail || railDocked?.matches) return;
        if (typeof historyRail.close === 'function' && historyRail.open) historyRail.close();
        else historyRail.removeAttribute('open');
        historyButton?.setAttribute('aria-expanded', 'false');
    }

    function scheduleCandidateExpiry(group) {
        if (candidateExpiryTimer !== null) clearTimeout(candidateExpiryTimer);
        candidateExpiryTimer = null;
        const expiresAt = Number(group?._candidateState?.view?.expires_at);
        if (!group || !Number.isFinite(expiresAt)) return;
        candidateExpiryTimer = setTimeout(() => {
            candidateExpiryTimer = null;
            syncCandidateButtons();
        }, Math.max(0, Math.min(2147483647, expiresAt * 1000 - Date.now() + 25)));
    }

    function expireCandidateCards(except = null) {
        if (candidateExpiryTimer !== null) clearTimeout(candidateExpiryTimer);
        candidateExpiryTimer = null;
        transcript?.querySelectorAll('.agent-candidates').forEach(group => {
            if (group !== except) group.dataset.expired = 'true';
        });
        syncCandidateButtons();
        if (except?.isConnected) scheduleCandidateExpiry(except);
    }

    function removeCandidateView(turn) {
        if (turn?.item) delete turn.item.dataset.replyCandidateRef;
        const group = turn?.candidateGroup;
        if (group) {
            group.remove();
            turn.candidateGroup = null;
        }
        expireCandidateCards();
    }

    function candidateStorageKey(ref) {
        return `mediaflux:agent:batch:${draftScope}:${sessionId}:${ref}`;
    }

    function saveCandidateDraft(group) {
        const state = group._candidateState;
        if (!state) return;
        try {
            sessionStorage.setItem(state.storageKey, JSON.stringify({
                positions: [...state.selected], target: state.target, expanded: state.details.open,
            }));
        } catch (_) { /* Storage can be disabled; keep the current in-memory selection. */ }
    }

    function candidateShortName(item) {
        const range = item.coverage;
        const coverage = Array.isArray(range) && Number.isInteger(range[1]) && Number.isInteger(range[2])
            ? `${range[0] ? `S${String(range[0]).padStart(2, '0')} · ` : ''}${String(range[1]).padStart(2, '0')}–${String(range[2]).padStart(2, '0')} 集`
            : clipText(item.title, 48);
        const specs = ['resolution', 'effect', 'media'].map(key => item.tags?.[key]).filter(value => typeof value === 'string' && value.trim() && !coverage.toLowerCase().includes(value.toLowerCase()));
        const title = clipText(item.media_title || item.title, 48);
        return `#${item.position} · ${title}${coverage !== title ? ` · ${coverage}` : ''}${specs.length ? ` · ${specs.join(' / ')}` : ''}`;
    }

    function syncCandidateButtons() {
        transcript?.querySelectorAll('.agent-candidates').forEach(group => {
            const state = group._candidateState;
            if (!state) return;
            const expired = group.dataset.expired === 'true' || !state.view.selection_ref || state.view.expires_at * 1000 <= Date.now();
            const available = state.view.targets?.find(target => target.value === state.target)?.available === true;
            const pending = Boolean(group.querySelector('.agent-confirmation-card:not(.is-expired)'));
            group.querySelectorAll('[data-candidate-control]').forEach(control => { control.disabled = busy || expired || pending; });
            state.preview.disabled = busy || expired || pending || !available || !state.selected.size;
            state.preview.textContent = group.dataset.previewing === 'true' ? '正在预检…' : `预览下载 ${state.selected.size} 项`;
            state.preview.setAttribute('aria-busy', String(group.dataset.previewing === 'true'));
            state.count.textContent = `已选 ${state.selected.size} / ${state.view.items.length} 项`;
            const occupied = new Set();
            let overlap = false;
            for (const item of state.view.items.filter(item => state.selected.has(item.position))) {
                if (!Array.isArray(item.coverage)) continue;
                const [season, start, end] = item.coverage;
                if (!Number.isInteger(start) || !Number.isInteger(end) || end - start > 1000) continue;
                for (let ep = start; ep <= end; ep++) {
                    const key = `${item.media_scope || item.media_title || ''}:${season}:${ep}`;
                    if (occupied.has(key)) overlap = true;
                    occupied.add(key);
                }
            }
            state.note.textContent = expired ? '此批候选仅供回看，请重新搜索后选择。'
                : pending ? '请核对下方整批预览，确认后才提交；取消可继续改选。'
                : !available ? '当前目标尚未配置或登录，请切换可用目标，或先完成设置。'
                : overlap ? '已选版本包含重叠集数；若不需要保留多个版本，请取消重叠项。'
                : '选择与切换目标不会提交下载；预检后仍需确认一次。';
            state.note.classList.toggle('is-warning', overlap && !expired);
            group.querySelectorAll('[data-candidate-position]').forEach(input => {
                input.checked = state.selected.has(Number(input.dataset.candidatePosition));
            });
        });
    }

    function renderCandidateView(turn, view) {
        if (!view || !Array.isArray(view.items) || typeof view.ref !== 'string' || !Number.isFinite(view.expires_at)) return;
        if (turn.candidateGroup?.dataset.candidateView === view.ref) return turn.candidateGroup;
        const items = view.items.filter(item => typeof item?.title === 'string' && Number.isInteger(item.position) && item.position > 0);
        if (!items.length) return;
        if (turn.item) turn.item.dataset.replyCandidateRef = view.ref;
        const previousGroup = turn.candidateGroup;
        const group = element('section', 'agent-candidates');
        group.dataset.candidateView = view.ref;
        group.setAttribute('aria-label', '资源批量选择');
        const heading = element('div', 'agent-candidates-heading');
        const recommended = (Array.isArray(view.recommended_positions) ? view.recommended_positions : []).filter(pos => items.some(item => item.position === pos));
        heading.append(element('strong', '', recommended.length ? '推荐组合' : '搜索结果'), element('span', '', `${items.length} 个版本`));
        const summary = element('ul', 'agent-candidate-recommendation');
        for (const item of items.filter(item => recommended.includes(item.position))) summary.append(element('li', '', candidateShortName(item)));
        if (!summary.childElementCount) summary.append(element('li', '', '请选择需要的版本，再预览下载。'));
        let stored = null;
        try { stored = JSON.parse(sessionStorage.getItem(candidateStorageKey(view.ref)) || 'null'); } catch (_) { /* Optional draft. */ }
        const positions = Array.isArray(stored?.positions) ? stored.positions : recommended;
        const receipt = view.last_result;
        const targets = Array.isArray(view.targets) ? view.targets : [];
        const target = [stored?.target, receipt?.target, view.target].find(value => targets.some(item => item.value === value)) || view.target || 'guangya';
        const handled = handledCandidatePositions(receipt, target);
        const selected = new Set(positions.filter(pos => items.some(item => item.position === pos) && !handled.includes(pos)));
        const toolbar = element('div', 'agent-candidate-toolbar');
        const targetLabel = element('label', 'agent-candidate-target');
        targetLabel.append(element('span', '', view.target_source === 'saved_preference' ? '下载目标 · 已保存偏好' : '下载目标 · 可切换'));
        const select = document.createElement('select');
        select.setAttribute('aria-label', '下载目标');
        select.dataset.candidateControl = 'target';
        for (const option of targets) {
            if (!['qb', 'guangya', 'both'].includes(option.value)) continue;
            const node = element('option', '', `${option.label}${option.available ? '' : '（未就绪）'}`);
            node.value = option.value;
            select.append(node);
        }
        select.value = target;
        targetLabel.append(select);
        const preview = element('button', 'agent-candidate-select');
        preview.type = 'button';
        preview.dataset.candidateControl = 'preview';
        preview.dataset.candidateSelect = view.selection_ref || '';
        toolbar.append(targetLabel, preview);
        const details = document.createElement('details');
        details.className = 'agent-candidates-more';
        details.open = stored?.expanded === true;
        const detailsTitle = element('summary', '', '挑选版本');
        const count = element('span', 'agent-candidate-count');
        detailsTitle.append(count);
        const list = element('div', 'agent-candidate-list');
        for (const item of items) {
            const row = element('article', 'agent-candidate-row');
            const label = element('label', 'agent-candidate-option');
            const input = document.createElement('input');
            input.type = 'checkbox';
            input.dataset.candidateControl = 'position';
            input.dataset.candidatePosition = String(item.position);
            input.setAttribute('aria-label', `选择候选 ${item.position}`);
            const info = element('span', 'agent-candidate-info');
            info.append(element('strong', '', candidateShortName(item)), element('span', 'agent-candidate-meta', [item.size_text, item.site_name].filter(Boolean).join(' · ')));
            label.append(input, info);
            const detail = document.createElement('details');
            detail.className = 'agent-candidate-detail';
            detail.append(element('summary', '', '详情'), element('p', '', item.title.slice(0, 300)));
            for (const reason of [...(Array.isArray(item.reasons) ? item.reasons : []), ...(Array.isArray(item.warnings) ? item.warnings : [])].filter(item => typeof item === 'string').slice(0, 8)) detail.append(element('p', '', reason.slice(0, 120)));
            row.append(label, detail);
            list.append(row);
            input.addEventListener('change', () => {
                if (input.checked) selected.add(item.position); else selected.delete(item.position);
                syncCandidateButtons(); saveCandidateDraft(group);
            });
        }
        details.append(detailsTitle, list);
        const note = element('p', 'agent-candidates-note');
        note.setAttribute('aria-live', 'polite');
        const output = element('div', 'agent-candidate-output');
        group._candidateState = {view: {...view, items}, selected, target, details, preview, count, note, output, storageKey: candidateStorageKey(view.ref)};
        select.addEventListener('change', () => {
            group._candidateState.target = select.value;
            for (const pos of handledCandidatePositions(group._candidateState.view.last_result, select.value)) selected.delete(pos);
            syncCandidateButtons(); saveCandidateDraft(group);
        });
        details.addEventListener('toggle', () => saveCandidateDraft(group));
        group.append(heading, summary);
        const coverageNotice = typeof view.coverage_notice === 'string' ? view.coverage_notice.trim() : '';
        if (coverageNotice) {
            const coverageNote = element('p', 'agent-candidates-note', coverageNotice);
            coverageNote.dataset.candidateCoverageNotice = 'true';
            group.append(coverageNote);
        }
        group.append(toolbar, note, details, output);
        turn.candidateGroup = group;
        if (previousGroup?.isConnected) previousGroup.replaceWith(group);
        else turn.card.append(group);
        if (typeof view.last_result?.text === 'string' && view.last_result.text) {
            const restored = element('section');
            output.append(restored);
            replaceApprovalWithResult(restored, view.last_result.text);
        }
        expireCandidateCards(group);
        scrollToBottom();
        return group;
    }

    async function selectCandidate(button) {
        const group = button.closest('.agent-candidates');
        const state = group?._candidateState;
        if (busy || button.disabled || !state) return;
        syncCandidateButtons();
        if (button.disabled) return;
        clearReceiptObserverForNewRequest();
        const selection = {ref: state.view.selection_ref, positions: [...state.selected].sort((a, b) => a - b), target: state.target};
        const message = `预览候选 ${selection.positions.map(pos => `#${pos}`).join('、')}，下载目标：${approvalTargetLabel(selection.target)}。`;
        const targetSessionId = sessionId;
        const requestId = createId('rq');
        const controller = new AbortController();
        const active = {
            controller, requestId, sessionId: targetSessionId,
            sessionGeneration: sessionLoadGeneration, kind: 'candidate_preview',
            turn: {boundSelection: true, failed: false}, candidateGroup: group,
            turnId: '', pollTimer: null, observerController: null, observing: false,
            protected: false, cancelAccepted: false,
        };
        ++sessionSnapshotRequest;
        activeRequest = active;
        group.dataset.previewing = 'true';
        setBusy(true);
        saveCandidateDraft(group);
        announce(responseStatus, '正在生成整批资源预览，尚未下载');
        try {
            const response = await queryRequest(message, requestId, controller.signal, selection, targetSessionId);
            if (!isCurrentActiveRequest(active)) return;
            const terminalEvent = await readEventStream(response, event => {
                if (!isCurrentActiveRequest(active)) return;
                if (event.request_id && String(event.request_id) !== active.requestId) return;
                active.turnId = active.turnId || String(event.turn_id || '');
                if (active.cancelAccepted && isTerminalEvent(event)) return;
                const payload = event.payload || {};
                consumeTerminalTask(event);
                if (event.type === 'effect.approval_required' && payload.plan) {
                    const plan = payload.plan;
                    if (plan.plan_id) expireVisibleApprovals(String(plan.plan_id));
                    const card = buildApproval({...plan, result: payload.result});
                    card._candidateSelection = selection;
                    state.output.replaceChildren(card);
                    active.pendingCard = card;
                } else if (event.type === 'turn.failed') {
                    const notice = element('p', 'agent-candidates-note agent-candidate-feedback', payload.message || '预检未完成，请重试。');
                    if (active.pendingCard?.isConnected) {
                        state.output.querySelector('.agent-candidate-feedback')?.remove();
                        state.output.append(notice);
                    } else state.output.replaceChildren(notice);
                } else if (event.type === 'turn.cancelled') {
                    state.output.replaceChildren(element('p', 'agent-candidates-note', '本次预检已停止。'));
                } else if (event.type === 'turn.completed') {
                    if (payload.status === 'approval_required') renderConfirmationWait(active.pendingCard, payload.confirmation_retry);
                    else state.output.replaceChildren(element('p', 'agent-candidates-note', payload.answer || '未生成可执行计划，请检查目标与资源状态。'));
                }
            });
            if (!isCurrentActiveRequest(active)) return;
            if (!terminalEvent || active.cancelAccepted) startActiveObservation(active);
            else {
                await reconcilePendingApprovals(active);
                if (!isCurrentActiveRequest(active)) return;
                announce(responseStatus, terminalEvent.type === 'turn.cancelled' ? '请求已停止' : '预检已完成');
                startReceiptObservation(active);
                refreshSessions({quiet: true});
            }
        } catch (error) {
            if (!isCurrentActiveRequest(active)) return;
            if (Number.isInteger(error?.httpStatus) && error.httpStatus >= 400 && error.httpStatus < 500) {
                const notice = element('p', 'agent-candidates-note agent-candidate-feedback', error.message || '预检未完成。');
                state.output.querySelector('.agent-candidate-feedback')?.remove();
                state.output.append(notice);
                announce(responseStatus, '预检请求未执行，请核对状态');
            } else startActiveObservation(active);
        } finally {
            if (activeRequest === active && !active.observing) {
                group.dataset.previewing = 'false';
                activeRequest = null;
                clearActiveObservation(active);
                setBusy(false);
                refreshSessions({quiet: true});
            }
        }
    }

    function hideRestoreNotice() {
        const transferFocus = restoreNotice?.contains(document.activeElement);
        if (restoreNotice) restoreNotice.hidden = true;
        if (restoreActions) restoreActions.hidden = true;
        if (transferFocus) promptInput?.focus({preventScroll: true});
    }

    function stopInitialRestore() {
        ++startupAttempt;
        startupController?.abort();
        startupController = null;
        initialRestore = false;
        consoleNode?.classList.remove('is-restoring');
        consoleNode?.removeAttribute('data-initial-restore');
        consoleNode?.setAttribute('aria-busy', 'false');
        hideRestoreNotice();
        syncSend();
    }

    async function restoreInitialSession() {
        const attempt = ++startupAttempt;
        const generation = sessionLoadGeneration;
        startupController?.abort();
        const controller = new AbortController();
        startupController = controller;
        syncSend();
        hideRestoreNotice();
        if (restoreText) restoreText.textContent = '正在恢复上次对话…';
        consoleNode?.setAttribute('aria-busy', initialRestore ? 'true' : 'false');
        // 不用闪烁骨架掩盖假空态；慢请求才给固定位置的文字反馈。
        const noticeTimer = setTimeout(() => {
            if (attempt === startupAttempt && initialRestore && restoreNotice) restoreNotice.hidden = false;
        }, 500);
        const timeout = setTimeout(() => controller.abort(), 12_000);
        try {
            const payload = await refreshSessions({quiet: true, signal: controller.signal});
            if (attempt !== startupAttempt || generation !== sessionLoadGeneration) return;
            if (!payload) throw new Error('会话列表暂不可用');
            // 没有本标签页记住的会话时，默认进入主要聊天。
            if (!startupHadSession && mainSessionId) rememberSession(mainSessionId);
            if (storedSessionId()) {
                const loaded = await loadSession(sessionId, {closeHistory: false, startup: true, signal: controller.signal});
                if (attempt !== startupAttempt) return;
                if (!loaded) throw new Error('会话内容暂不可用');
            }
            stopInitialRestore();
            void loadTaskRecovery();
            setConsoleEmpty(!transcript?.childElementCount);
        } catch (_) {
            if (attempt !== startupAttempt) return;
            if (initialRestore && restoreNotice) {
                restoreNotice.hidden = false;
                if (restoreActions) restoreActions.hidden = false;
                if (restoreText) restoreText.textContent = controller.signal.aborted
                    ? '恢复对话超时。可以重试，或开始新会话；已有历史不会被删除。'
                    : '暂时无法恢复上次对话。可以重试，或开始新会话；已有历史不会被删除。';
                consoleNode?.setAttribute('aria-busy', 'false');
            }
        } finally {
            clearTimeout(noticeTimer);
            clearTimeout(timeout);
            if (startupController === controller) startupController = null;
            syncSend();
        }
    }

    function syncViewportHeight() {
        const height = window.visualViewport?.height || window.innerHeight;
        document.documentElement.style.setProperty('--agent-viewport-height', `${Math.round(height)}px`);
        consoleNode?.style.setProperty('--agent-composer-height', `${Math.round(composer?.getBoundingClientRect().height || 100)}px`);
    }

    composer?.addEventListener('submit', (event) => {
        event.preventDefault();
        if (!composingPrompt) void sendQuery(promptInput?.value || '');
    });
    promptInput?.addEventListener('compositionstart', () => { composingPrompt = true; });
    promptInput?.addEventListener('compositionend', () => { composingPrompt = false; });
    promptInput?.addEventListener('input', () => { cancelMagnetCheck(); resizePrompt(); saveDraft(); });
    let scrollPillFrame = 0;
    transcript?.addEventListener('scroll', () => {
        followOutput = transcriptNearBottom();
        if (scrollPillFrame) return;
        scrollPillFrame = requestAnimationFrame(() => { scrollPillFrame = 0; syncScrollPill(); });
    }, {passive: true});
    newRepliesButton?.addEventListener('click', () => scrollToBottom(true));
    function handlePageHide(event) {
        saveDraft();
        if (!event.persisted) clearDownloadCards();
        else {
            cancelMagnetCheck();
            attachmentRead += 1;
            magnetDialog?.close({restoreFocus: false, detach: true});
        }
        if (activeRequest?.receiptOnly) receiptResumeNeeded = true;
        ++sessionLoadGeneration;
        ++sessionNavigationGeneration;
        invalidateActiveRequest();
        startupController?.abort();
        historyController?.abort();
        if (candidateExpiryTimer !== null) clearTimeout(candidateExpiryTimer);
        candidateExpiryTimer = null;
    }

    function handlePageShow(event) {
        if (event.persisted) {
            for (const card of downloadCards.values()) card.resume?.();
            receiptResumeNeeded = true;
            resumeReceiptObservation();
        }
    }

    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('pageshow', handlePageShow);
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) pauseReceiptObservation();
        else resumeReceiptObservation();
    });
    window.addEventListener('blur', pauseReceiptObservation);
    window.addEventListener('focus', resumeReceiptObservation);
    promptInput?.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composingPrompt || event.keyCode === 229) return;
        event.preventDefault();
        composer?.requestSubmit();
    });
    sessionStopButton?.addEventListener('click', stopSessionTasks);
    magnetCancelButton?.addEventListener('click', () => {
        cancelMagnetCheck();
        announce(responseStatus, '已取消磁力预览，已保留输入');
        promptInput?.focus();
    });
    newSessionButton?.addEventListener('click', startNewSession);
    document.getElementById('agentRestoreRetry')?.addEventListener('click', restoreInitialSession);
    document.getElementById('agentRestoreNew')?.addEventListener('click', startNewSession);
    mainChatButton?.addEventListener('click', openMainChat);
    const attachFile = document.getElementById('agentAttachFile');
    attachButton?.addEventListener('click', () => attachFile?.click());
    attachFile?.addEventListener('change', async () => {
        const file = attachFile.files?.[0];
        attachFile.value = '';
        if (!file || attachButton?.disabled || viewingChannel) return;
        const read = ++attachmentRead;
        cancelMagnetCheck();
        if (/\.txt$/i.test(file.name) && magnetDialog) {
            const owner = {sessionId, sessionGeneration: sessionLoadGeneration};
            try {
                const text = await magnetBatch.readTextFile(file);
                if (read === attachmentRead && isCurrentSessionOwner(owner)) {
                    magnetDialog.open(attachButton, {text, start: true});
                }
            } catch (error) {
                if (read === attachmentRead && isCurrentSessionOwner(owner)) magnetNotice(error.message);
            }
            return;
        }
        if (!/.+\.torrent$/i.test(file.name)) {
            magnetNotice('请选择 .torrent 种子或 .txt 磁力列表。');
            return;
        }
        void createDownloadCard({file});
    });
    promptInput?.addEventListener('paste', (event) => {
        if (event.defaultPrevented || viewingChannel || composingPrompt) return;
        const text = (event.clipboardData?.getData('text/plain') || '').replace(/\r\n?/g, '\n');
        if (!MAGNET_TEXT.test(text)) return;
        const {value, selectionStart, selectionEnd} = promptInput;
        const before = value.slice(0, selectionStart);
        const after = value.slice(selectionEnd);
        const merged = before + text + after;
        event.preventDefault();
        if (magnetBatch?.textTooLong(merged)) {
            magnetNotice('列表超过 262144 字符，请缩短后重试。');
            return;
        }
        cancelMagnetCheck();
        const startPreview = canSendQuery() && !replyDraft && !(before + after).trim();
        const url = startPreview && standaloneMagnet(text);
        if (url) {
            openMagnetCard(url);
            return;
        }
        promptInput.value = merged;
        promptInput.setSelectionRange(before.length + text.length, before.length + text.length);
        resizePrompt();
        saveDraft();
        if (startPreview && !quotedMagnet(merged)) void routeMagnet(merged.trim());
    });
    channelList?.addEventListener('click', (event) => {
        const open = event.target.closest('[data-channel-open]');
        const remove = event.target.closest('[data-channel-delete]');
        if (open) openChannel(open.dataset.channelOpen || '');
        if (remove) deleteChannel(remove.dataset.channelDelete || '');
    });
    document.getElementById('agentReplyCancel')?.addEventListener('click', () => { setReply(''); promptInput?.focus(); });
    // 常驻会话栏没有“打开”动作；回到页面时刷新列表，及时发现新旁聊或登录主体变化。
    window.addEventListener('focus', () => { if (railDocked?.matches && !startupController) refreshSessions({quiet: true}); });
    railDocked?.addEventListener?.('change', syncRailMode);
    syncRailMode();
    historyButton?.addEventListener('click', openHistoryRail);
    historyRail?.addEventListener('cancel', (event) => {
        event.preventDefault();
        closeHistoryRail();
    });
    historyRail?.addEventListener('click', (event) => {
        if (event.target === historyRail || event.target.closest('[data-agent-history-close]')) closeHistoryRail();
    });
    let searchTimer = 0;
    sessionSearch?.addEventListener('input', () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(runSearch, 250);
    });
    searchResults?.addEventListener('click', (event) => {
        const result = event.target.closest('[data-search-session], [data-search-channel]');
        if (!result) return;
        if (result.dataset.searchChannel) openChannel(result.dataset.searchChannel);
        else loadSession(result.dataset.searchSession || '');
    });
    document.querySelectorAll('[data-group-toggle]').forEach(button => {
        button.addEventListener('click', () => toggleGroup(button.dataset.groupToggle));
    });
    applyGroupState();
    document.addEventListener('click', (event) => {
        const more = event.target.closest('.agent-row-more');
        if (more) {
            toggleRowMenu(more);
            return;
        }
        if (event.target.closest('.agent-row-menu-item') || !event.target.closest('.agent-row-menu')) closeRowMenus();
    }, true);
    document.addEventListener('keydown', (event) => {
        const menu = document.querySelector('.agent-row-menu:not([hidden])');
        if (!menu) return;
        if (event.key === 'Escape' || event.key === 'Tab') {
            const trigger = menu.parentElement?.querySelector('.agent-row-more');
            closeRowMenus();
            if (event.key === 'Escape') {
                event.preventDefault();
                event.stopPropagation();
            }
            trigger?.focus({preventScroll: true});
            return;
        }
        if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const choices = [...menu.querySelectorAll('button:not(:disabled)')];
        const current = choices.indexOf(document.activeElement);
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? choices.length - 1
            : (current + (event.key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length;
        choices[next]?.focus({preventScroll: true});
    }, true);
    window.addEventListener('resize', () => closeRowMenus(), {passive: true});
    historyRail?.addEventListener('scroll', (event) => {
        const menu = document.querySelector('.agent-row-menu:not([hidden])');
        if (menu && !event.target.closest('.agent-row-menu')) positionRowMenu(menu);
    }, {capture: true, passive: true});
    sessionList?.addEventListener('click', (event) => {
        const open = event.target.closest('[data-session-open]');
        const remove = event.target.closest('[data-session-delete]');
        const rename = event.target.closest('[data-session-rename]');
        const pin = event.target.closest('[data-session-pin]');
        if (rename) editSessionTitle(rename.dataset.sessionRename);
        if (pin) {
            const item = sessionItems.find(item => item.session_id === pin.dataset.sessionPin);
            if (item) patchSession(item.session_id, {pinned: !item.pinned});
        }
        if (open) loadSession(open.dataset.sessionOpen || '');
        if (remove) deleteSession(remove.dataset.sessionDelete || '');
    });
    transcript?.addEventListener('click', (event) => {
        const reply = event.target.closest('[data-reply-message]');
        if (reply) {
            const article = reply.closest('.agent-message');
            // 与回答正文共用可撤销的引用栏，直接下载仅引用实际提交回执。
            const narrative = [...(article?.querySelectorAll('.agent-narrative') || [])].map(node => node.innerText).join('\n').trim();
            setReply(article?.dataset.downloadReceipt || narrative || article?.querySelector('.agent-message-body')?.innerText || '',
                article?.dataset.replyCandidateRef || '');
        }
        const quote = event.target.closest('[data-quote-jump]');
        if (quote) jumpToQuoted(quote.dataset.quoteJump || '');
        const candidate = event.target.closest('[data-candidate-select]');
        if (candidate) selectCandidate(candidate);
        const confirm = event.target.closest('[data-effect-confirm]');
        const cancel = event.target.closest('[data-effect-cancel]');
        const explain = event.target.closest('[data-effect-explain]');
        if (explain) explainEffect(explain);
        if (confirm) confirmEffect(confirm);
        if (cancel) cancelEffect(cancel);
    });
    page.addEventListener('click', (event) => {
        const action = event.target.closest('[data-agent-action-key]');
        if (action && !action.disabled) sendQuery(action.dataset.agentActionTitle, action.dataset.agentActionKey);
        const draft = event.target.closest('[data-agent-draft]');
        if (draft) fillDraft(draft.dataset.agentDraft, draft.dataset.agentReplyTo, draft.dataset.agentReplyCandidateRef);
    });
    window.visualViewport?.addEventListener('resize', syncViewportHeight, {passive: true});
    window.addEventListener('resize', syncViewportHeight, {passive: true});

    syncViewportHeight();
    setConsoleEmpty(!initialRestore);
    refreshNextActions();
    renderIcons(page);
    restoreInitialSession();
})();
