// 下载中心和 Agent 共用同一份预览、选集和回执。
(function () {
    'use strict';

    const TEXT_LIMIT = 262144;
    const STATUS = {
        submitted: '已提交', duplicate: '已存在', failed: '失败',
        partial: '部分提交', manual_review: '待核对',
    };

    function node(tag, className, text) {
        const result = document.createElement(tag);
        if (className) result.className = className;
        if (text) result.textContent = text;
        return result;
    }

    function button(text) {
        const result = node('button', 'jump-btn', text);
        result.type = 'button';
        return result;
    }

    function checkbox() {
        const result = node('input');
        result.type = 'checkbox';
        return result;
    }

    function textTooLong(text) {
        return text.length > TEXT_LIMIT && Array.from(text).length > TEXT_LIMIT;
    }

    function checkText(text) {
        if (textTooLong(text)) throw new Error('列表超过 262144 字符，请缩短后重试。');
        if (!text.trim()) throw new Error('请先输入磁力链接或导入 TXT。');
    }

    async function readTextFile(file) {
        if (!/\.txt$/i.test(file.name)) throw new Error('请选择 .txt 文本文件。');
        if (file.size > 4 * TEXT_LIMIT + 3) throw new Error('TXT 超过 262144 字符，请拆分后导入。');
        const text = await file.text();
        checkText(text);
        return text;
    }

    async function post(action, body, options = {}) {
        const response = await fetch('/api/downloads/magnets/' + action, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body), ...options,
        });
        const data = await response.json().catch(() => null);
        if (!response.ok || !data || typeof data !== 'object' || data.error) {
            throw new Error(data?.error || (typeof data?.detail === 'string' ? data.detail : '')
                || '磁力请求未取得有效响应（HTTP ' + response.status + '）。');
        }
        return data;
    }

    async function preview(text, {automatic = false} = {}) {
        checkText(text);
        const data = await post('preview', {text, automatic});
        if (automatic && data.chat === true) return data;
        if (!Array.isArray(data.items) || (data.items.length && !data.token)) {
            discard(data.token);
            throw new Error('未收到有效的磁力预览，请重试。');
        }
        return data;
    }

    function discard(token) {
        if (token) void post('cancel', {token}, {keepalive: true}).catch(() => {});
    }

    const sizeFormatter = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 1});
    function displaySize(bytes) {
        if (!(bytes > 0)) return '';
        const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
        const unit = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
        return sizeFormatter.format(bytes / (1024 ** unit)) + ' ' + units[unit];
    }

    function create(dialog, {onReceipt} = {}) {
        const modal = window.createAppModal?.(dialog, {onRequestClose: () => close()});
        if (!modal) return null;
        const byData = name => dialog.querySelector('[data-magnet-' + name + ']');
        const heading = dialog.querySelector('h2');
        const panes = {entry: byData('entry'), review: byData('review'), receipt: byData('receipt')};
        const scroll = dialog.querySelector('.magnet-batch-body');
        const input = dialog.querySelector('#magnetBatchText');
        const target = dialog.querySelector('#magnetBatchTarget');
        const fileInput = byData('file');
        const fileButton = byData('file-button');
        const counts = byData('counts');
        const list = byData('rows');
        const results = byData('results');
        const records = byData('records');
        const versions = byData('versions');
        const selectionButtons = [...dialog.querySelectorAll('[data-magnet-select]')];
        const closeButtons = [...dialog.querySelectorAll('[data-modal-close]')];
        const dismiss = byData('dismiss');
        const edit = byData('edit');
        const primary = byData('primary');
        const status = byData('status');
        let state = null;

        function close({restoreFocus = true, detach = false} = {}) {
            if (!state || (state.pending === 'submit' && !detach)) return;
            if (state.pending !== 'submit') discard(state.plan?.token);
            state = null;
            input.value = fileInput.value = '';
            list.replaceChildren();
            results.replaceChildren();
            modal.close({restoreFocus});
        }

        function setStatus(message, error = false) {
            if (status.textContent !== message) status.textContent = message;
            status.classList.toggle('is-error', error);
        }

        function setPane(pane) {
            state.pane = pane;
            for (const [name, element] of Object.entries(panes)) element.hidden = name !== pane;
            scroll.scrollTop = 0;
        }

        function option() {
            return state.plan?.targets[target.selectedIndex];
        }

        function canSelect(row) {
            const destination = option();
            if (row.item.disabled || !row.retryAllowed || !destination?.ready) return false;
            if (destination.target !== 'qb' && (row.item.resolve_error || !row.files.length)) return false;
            return !row.files.length || row.files.some(file => !file.locked);
        }

        function choose(row, selected) {
            if (selected && !versions.checked && row.item.group) {
                for (const other of state.rows.values()) {
                    if (other !== row && other.item.group === row.item.group) other.selected = false;
                }
            }
            row.selected = selected;
        }

        function selectRows(rows) {
            const selected = new Set();
            const byGroup = new Map();
            for (const row of rows) {
                const group = !versions.checked && row.item.group;
                if (!group) selected.add(row);
                else if (!byGroup.has(group) || row.item.recommended) byGroup.set(group, row);
            }
            for (const row of byGroup.values()) selected.add(row);
            for (const row of state.rows.values()) row.selected = selected.has(row);
        }

        function rowTitle(item) {
            return item.display_title || item.title;
        }

        function sync() {
            if (!state) return;
            const pending = state.pending;
            closeButtons.forEach(control => { control.disabled = pending === 'submit'; });
            dismiss.textContent = state.pane === 'receipt' ? '关闭' : '取消';
            edit.hidden = state.pane !== 'review' || Boolean(state.retry);
            edit.disabled = Boolean(pending);
            primary.setAttribute('aria-busy', String(pending === 'preview' || pending === 'submit'));
            input.readOnly = fileButton.disabled = Boolean(pending);
            primary.hidden = state.pane === 'receipt' && !state.retryable?.size;
            if (state.pane === 'entry') {
                primary.textContent = pending === 'preview' ? '正在解析…' : '预览文件';
                primary.disabled = Boolean(pending) || !input.value.trim();
                setStatus(pending === 'preview' ? '正在解析磁力和文件清单…' : state.message, !pending && Boolean(state.message));
                return;
            }
            if (state.pane === 'receipt') {
                primary.textContent = '重新预览可重试项';
                primary.disabled = Boolean(pending);
                setStatus(pending === 'preview' ? '正在重新核对未受理的资源…' : state.message || state.receiptSummary,
                    !pending && Boolean(state.message));
                return;
            }
            const destination = option();
            const showDirectories = state.showDirectories && destination && destination.target !== 'qb' && !destination.nsfw_source_id;
            const selected = [];
            let selectable = false;
            let hasFiles = false;
            let whole = 0;
            let fileCount = 0;
            for (const row of state.rows.values()) {
                const available = canSelect(row);
                selectable ||= available;
                hasFiles ||= available && row.files.length > 0;
                const isSelected = available && row.selected;
                if (isSelected) {
                    selected.push(row);
                    if (row.files.length) fileCount += row.chosen.size;
                    else whole += 1;
                }
                row.node.classList.toggle('is-selected', isSelected);
                row.check.checked = row.whole.checked = isSelected;
                row.check.disabled = row.whole.disabled = !available || Boolean(pending);
                row.wholeLabel.hidden = Boolean(row.files.length) || row.item.disabled || !row.retryAllowed || destination?.target !== 'qb';
                row.fileToggle.hidden = !row.files.length || !row.retryAllowed || row.item.disabled;
                row.fileToggle.disabled = Boolean(pending);
                row.fileToggle.textContent = '文件 ' + row.chosen.size + '/' + row.files.length;
                row.directory.hidden = !showDirectories || !row.item.directory;
                const pickFile = row.files.length > 0 && isSelected && row.chosen.size === 0;
                const reason = !row.retryAllowed ? '本次仅可重试未受理条目'
                    : pickFile ? '请至少选择一个文件'
                        : row.retryFilesChanged ? '文件清单有变化，请重新核对选择'
                            : [row.item.reason, row.item.resolve_error || (!row.files.length && destination?.target !== 'qb'
                                && !row.item.disabled ? '当前目标需要文件清单' : '')].filter(Boolean).join(' · ');
                row.reason.textContent = [row.item.request_id ? '请求 #' + row.item.request_id : '', reason].filter(Boolean).join(' · ');
                row.reason.hidden = !row.reason.textContent;
                if (row.fileAll) row.fileAll.disabled = !available || Boolean(pending);
                for (const [file, check] of row.fileControls) {
                    check.checked = row.chosen.has(file.index);
                    check.disabled = !available || file.locked || Boolean(pending);
                }
            }
            target.disabled = Boolean(pending);
            versions.disabled = !selectable || Boolean(pending);
            selectionButtons.forEach(control => { control.disabled = !hasFiles || Boolean(pending); });
            const missingFiles = selected.some(row => row.files.length > 0 && !row.chosen.size);
            primary.disabled = Boolean(pending) || !destination?.ready || !selected.length || missingFiles;
            primary.textContent = pending === 'submit' ? '正在提交…' : '确认下载';
            const summary = '已选 ' + selected.length + ' 条 · ' + fileCount + ' 个文件' + (whole ? ' · ' + whole + ' 个整包' : '');
            const unavailable = state.plan.targets.some(item => item.ready) ? '所选目标未就绪，请重新选择下载目标。' : '暂无就绪的下载目标';
            setStatus(pending === 'submit' ? summary + ' · 正在提交' : !destination?.ready ? unavailable
                : missingFiles ? '请为已勾选的资源选择文件' : summary);
        }

        function showFiles(row) {
            if (row.fileAll) {
                row.fileBox.hidden = !row.fileBox.hidden;
                row.fileToggle.setAttribute('aria-expanded', String(!row.fileBox.hidden));
                return;
            }
            const all = button('全选文件');
            all.addEventListener('click', () => {
                row.chosen = new Set(row.files.filter(file => !file.locked).map(file => file.index));
                row.retryFilesChanged = false;
                choose(row, row.chosen.size > 0);
                sync();
            });
            const fileList = node('ul');
            for (const file of row.files) {
                const fileRow = node('li');
                const label = node('label', 'magnet-batch-file-label');
                const check = checkbox();
                const description = node('span', '', file.name);
                const details = [displaySize(file.size), file.exclude_reason];
                if (file.archived_video_index != null) {
                    details.push(file.archived_video_index === file.index ? '已归档' : '对应视频已归档');
                }
                description.append(node('small', '', details.filter(Boolean).join(' · ')));
                row.fileControls.set(file, check);
                label.append(check, description);
                fileRow.append(label);
                fileList.append(fileRow);
                check.addEventListener('change', () => {
                    if (check.checked) row.chosen.add(file.index);
                    else row.chosen.delete(file.index);
                    row.retryFilesChanged = false;
                    choose(row, row.chosen.size > 0);
                    sync();
                });
            }
            row.fileBox.append(node('p', 'magnet-batch-source-name', row.item.title), all, fileList);
            row.fileAll = all;
            row.fileBox.hidden = false;
            row.fileToggle.setAttribute('aria-expanded', 'true');
            sync();
        }

        function buildRow(item, retry) {
            const files = Array.isArray(item.files) ? item.files : [];
            const media = files.filter(file => file.selected && !file.locked).map(file => file.index);
            const frozen = retry?.get(item.id);
            const retryAllowed = !retry || Boolean(frozen);
            const previousFiles = frozen?.chosen || [];
            const retryFilesChanged = previousFiles.some(previous => !files.some(file =>
                !file.locked && file.index === previous.index && file.name === previous.name && file.size === previous.size));
            const indexes = retry ? previousFiles.map(file => file.index) : media;
            const chosen = new Set(retryFilesChanged ? [] : indexes);

            const li = node('li', 'magnet-batch-row');
            li.dataset.magnetId = String(item.id);
            li.classList.toggle('is-unavailable', Boolean(item.disabled));
            const head = node('div', 'magnet-batch-row-head');
            const label = node('label', 'magnet-batch-item-label');
            const check = checkbox();
            check.hidden = !files.length;
            const title = node('strong', '', rowTitle(item));
            title.title = item.title;
            label.append(check, node('small', 'magnet-batch-row-number', '#' + item.id), title);
            const fileToggle = button('');
            const fileBox = node('div', 'magnet-batch-file-box');
            fileBox.id = 'magnet-batch-files-' + item.id;
            fileBox.hidden = true;
            fileToggle.setAttribute('aria-expanded', 'false');
            fileToggle.setAttribute('aria-controls', fileBox.id);
            fileToggle.setAttribute('aria-label', '选择文件 · ' + item.title);
            const wholeLabel = node('label', 'magnet-batch-whole');
            const whole = checkbox();
            whole.setAttribute('aria-label', '下载整包 · ' + item.title);
            wholeLabel.append(whole, document.createTextNode('下载整包'));
            head.append(label, files.length ? fileToggle : wholeLabel);
            const partialArchive = !item.in_library && files.some(file => file.archived_video_index != null);
            const details = node('p', 'magnet-batch-row-meta', [
                item.episode_label, item.version_label || item.quality, displaySize(item.size),
                item.version_label ? '' : item.recommended ? '推荐' : item.group ? '备选版本' : '',
                item.in_library ? '已归档' : '', partialArchive ? '部分视频已归档' : '',
            ].filter(Boolean).join(' · '));
            details.hidden = !details.textContent;
            const directory = node('p', 'magnet-batch-row-meta', '目录 · ' + (item.directory || ''));
            const reason = node('p', 'magnet-batch-row-reason');
            li.append(head, details, directory, reason, fileBox);
            const row = {
                item, files, media, chosen, retryAllowed, retryFilesChanged,
                selected: !item.disabled && files.length > 0 && (retry ? retryAllowed && chosen.size > 0 : item.selected),
                node: li, check, fileToggle, fileBox, whole, wholeLabel, directory, reason, fileControls: new Map(),
            };
            check.addEventListener('change', () => { choose(row, check.checked); sync(); });
            whole.addEventListener('change', () => { choose(row, whole.checked); sync(); });
            fileToggle.addEventListener('click', () => showFiles(row));
            return row;
        }

        function applyPreview(data, retry = null, preferred = null) {
            if (!data.items.length) {
                discard(data.token);
                state.message = '没有可预览的磁力 · 无效 ' + (data.invalid || 0) + ' 条 · 重复 ' + (data.duplicates || 0) + ' 条';
                return;
            }
            const targets = Array.isArray(data.targets) ? data.targets : [];
            state.plan = {...data, targets};
            state.retry = retry;
            state.rows = new Map(data.items.map(item => [item.id, buildRow(item, retry)]));
            state.showDirectories = new Set(data.items.map(item => item.directory).filter(Boolean)).size > 1;
            const options = targets.map(item => {
                const caption = (item.label || item.target) + (item.ready ? '' : ' · 未就绪');
                const element = new Option(caption);
                element.disabled = !item.ready;
                return element;
            });
            target.replaceChildren(...options);
            const requested = preferred || (data.target ? {target: data.target} : null);
            const position = requested ? targets.findIndex(item => item.target === requested.target
                && item.nsfw_source_id === requested.nsfw_source_id) : targets.findIndex(item => item.ready);
            target.selectedIndex = position;
            versions.checked = Boolean(retry && versions.checked);
            selectRows([...state.rows.values()].filter(row => row.selected));
            counts.textContent = '资源 ' + state.rows.size + ' 条 · 无效 ' + (data.invalid || 0) + ' 条 · 重复 ' + (data.duplicates || 0) + ' 条';
            const ordered = [...state.rows.values()].sort((first, second) => Number(first.item.disabled) - Number(second.item.disabled));
            list.replaceChildren(...ordered.map(row => row.node));
            state.message = '';
            setPane('review');
        }

        async function loadPreview(retry = null) {
            const current = state;
            current.pending = 'preview';
            const text = retry ? current.text : input.value.trim();
            sync();
            try {
                const data = await preview(text);
                if (state !== current) {
                    discard(data.token);
                    return;
                }
                current.text = text;
                applyPreview(data, retry, current.submittedTarget || current.preferred);
            } catch (error) {
                if (state === current) current.message = error.message;
            } finally {
                if (state === current) {
                    current.pending = '';
                    sync();
                }
            }
        }

        function renderReceipt(frozen, response) {
            const reported = new Map(response?.items.map(result => [result.id, result]));
            state.retryable = new Map();
            const rows = [];
            for (const [id, row] of frozen) {
                const result = reported.get(id);
                const outcome = Object.hasOwn(STATUS, result?.status) ? result.status : 'manual_review';
                if (outcome === 'failed' && result.retryable === true) state.retryable.set(id, row);
                const li = node('li', 'magnet-batch-row');
                const head = node('div', 'magnet-batch-row-head');
                const heading = node('strong', 'magnet-batch-item-label',
                    ['#' + id, rowTitle(row.item), row.item.episode_label, row.item.version_label || row.item.quality].filter(Boolean).join(' · '));
                const mark = node('span', 'magnet-batch-outcome', STATUS[outcome]);
                mark.dataset.status = outcome;
                head.append(heading, mark);
                const detail = [result?.request_id ? '请求 #' + result.request_id : '',
                    result?.message || (outcome === 'manual_review' ? '未收到逐条回执，请先核对下载记录。' : '')].filter(Boolean);
                li.append(head, node('p', 'magnet-batch-row-meta', detail.join(' · ')));
                rows.push(li);
            }
            results.replaceChildren(...rows);
            records.href = !response || response.failed ? '/downloads?view=issues' : '/downloads?view=logs';
            state.receiptSummary = response ? '已提交 ' + response.submitted + ' 条 · 未全部受理 '
                + response.failed + ' 条 · 跳过 ' + response.skipped + ' 条' : '提交结果未核实，请先核对下载记录。';
            setPane('receipt');
        }

        async function submit() {
            const current = state;
            const destination = option();
            const frozen = new Map();
            const items = [];
            for (const row of current.rows.values()) {
                if (!row.selected || !canSelect(row)) continue;
                items.push(row.files.length ? {id: row.item.id, file_indexes: [...row.chosen].sort((a, b) => a - b)}
                    : {id: row.item.id, whole: true});
                frozen.set(row.item.id, {item: row.item, chosen: row.files.filter(file => row.chosen.has(file.index))});
            }
            const body = {token: current.plan.token, target: destination.target, items};
            if (destination.nsfw_source_id) body.nsfw_source_id = destination.nsfw_source_id;
            current.pending = 'submit';
            current.submittedTarget = destination;
            current.onSubmit?.();
            sync();
            let result = null;
            try {
                result = await post('submit', body);
                if (state !== current) return;
                if (!Array.isArray(result.items)) throw new Error('未收到逐条回执。');
                renderReceipt(frozen, result);
            } catch (error) {
                if (state !== current) return;
                result = null;
                renderReceipt(frozen, null);
                current.message = '请先核对下载记录。' + error.message;
            } finally {
                current.plan = null;
                current.pending = '';
                if (state === current) sync();
            }
            if (result) onReceipt?.(result);
        }

        primary.addEventListener('click', () => {
            if (!state || primary.disabled) return;
            if (state.pane === 'entry') void loadPreview();
            else if (state.pane === 'receipt') void loadPreview(state.retryable);
            else void submit();
        });
        edit.addEventListener('click', () => {
            discard(state.plan.token);
            state.plan = null;
            setPane('entry');
            sync();
            input.focus();
        });
        target.addEventListener('change', sync);
        versions.addEventListener('change', () => {
            if (!versions.checked) selectRows([...state.rows.values()].filter(row => row.selected));
            sync();
        });
        selectionButtons.forEach(control => control.addEventListener('click', () => {
            const action = control.dataset.magnetSelect;
            const rows = [...state.rows.values()].filter(row => canSelect(row) && row.files.length);
            if (action === 'archives') {
                for (const row of rows) {
                    if (!row.selected) continue;
                    if (row.item.in_library) row.selected = false;
                    else if (row.chosen.size) {
                        for (const file of row.files) {
                            if (file.archived_video_index != null) row.chosen.delete(file.index);
                        }
                        row.selected = row.chosen.size > 0;
                    }
                }
            } else if (action === 'media') {
                for (const row of rows) {
                    row.chosen = new Set(row.media);
                    row.retryFilesChanged = false;
                }
                for (const row of state.rows.values()) {
                    if (!row.chosen.size) row.selected = false;
                }
            } else {
                selectRows(rows.filter(row => action === 'all' || !row.selected));
            }
            sync();
        }));
        input.addEventListener('input', () => { state.message = ''; sync(); });
        fileButton.addEventListener('click', () => fileInput.click());
        fileInput.addEventListener('change', async () => {
            const file = fileInput.files?.[0];
            fileInput.value = '';
            if (!file || !state || state.pending) return;
            const current = state;
            current.pending = 'file';
            sync();
            try {
                const text = await readTextFile(file);
                if (state !== current) return;
                const joined = [input.value.trim(), text.trim()].filter(Boolean).join('\n');
                checkText(joined);
                input.value = joined;
                current.message = '';
            } catch (error) {
                if (state === current) current.message = error.message;
            } finally {
                if (state === current) {
                    current.pending = '';
                    sync();
                }
            }
        });

        function open(trigger, {text = '', prepared = null, start = false, preferred = null, onSubmit = null} = {}) {
            if (state?.pending === 'submit') {
                discard(prepared?.token);
                return false;
            }
            close({restoreFocus: false});
            state = {text, preferred, onSubmit, message: '', pane: 'entry'};
            input.value = text;
            versions.checked = false;
            setPane('entry');
            if (prepared) applyPreview(prepared, null, preferred);
            sync();
            modal.open(trigger, {initialFocus: heading});
            if (start) void loadPreview();
            return true;
        }

        return {open, close};
    }

    window.magnetBatch = {create, preview, discard, readTextFile, textTooLong};
}());
