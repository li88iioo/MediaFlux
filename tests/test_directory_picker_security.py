"""目录选择器虚拟根拦截与交互防护单元测试。"""
from __future__ import annotations

import json
import subprocess
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "app" / "static" / "js" / "app.js"


class DirectoryPickerSecurityCodeContractTests(unittest.TestCase):
    def test_app_js_has_virtual_root_guard_contracts(self):
        js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("function isVirtualRootId(id, path)", js)
        self.assertIn("raw === 'undefined' || raw === 'null'", js)
        self.assertIn("const isVirtual = isVirtualRootId(current.id, current.path);", js)
        self.assertIn(
            "const isDisallowedRoot = !allowRoot && String(current.id) === String(options.rootId || '0');",
            js,
        )
        self.assertIn("selectCurrent.disabled = disabled;", js)
        self.assertIn("虚拟根入口不可选，请进入具体驱动器或目录", js)
        self.assertIn("当前根目录不可选，请选择子目录", js)
        self.assertIn("if (isVirtualRootId(value.id, value.path)) return;", js)
        self.assertIn("directory.file_id ?? directory.id ?? directory.path", js)
        self.assertNotIn(
            "function updateSelectionControls() {\n            if (!multiple) return;",
            js,
        )
        self.assertIn("dialog?.setAttribute('aria-labelledby', title.id);", js)
        self.assertIn("lifecycle = window.createAppModal(modal", js)
        self.assertIn("fetchDirectory(nextId, {signal: controller.signal})", js)
        self.assertIn("navigator?.cancel();", js)

    def test_all_custom_directory_loaders_forward_abort_signal(self):
        expected_contracts = {
            "app/static/js/media-libraries.js": (
                "fetchDirectory: async (path, {signal} = {}) =>",
                "api(`${endpoint}?${query}`, {signal})",
            ),
            "app/static/js/guangya-strm.js": (
                "fetchDirectory: async (path, {signal} = {}) =>",
                "fetch(`/api/local-media/directories?${query.toString()}`, {signal})",
            ),
            "app/templates/guangya.html": (
                "fetchDirectory: (id,{signal}={})=>",
                "gyApi('/dirs?parent_id='+encodeURIComponent(id),{signal})",
            ),
        }
        for relative_path, contracts in expected_contracts.items():
            with self.subTest(path=relative_path):
                source = (ROOT / relative_path).read_text(encoding="utf-8")
                for contract in contracts:
                    self.assertIn(contract, source)


class DirectoryPickerSecurityNodeHarnessTests(unittest.TestCase):
    @staticmethod
    def _run_node_script(script: str):
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=str(ROOT),
        )
        if result.returncode != 0:
            raise AssertionError(
                f"Node.js script failed with code {result.returncode}:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
            )
        return json.loads(result.stdout.strip()) if result.stdout.strip() else {}

    def test_directory_picker_node_simulation(self):
        harness = textwrap.dedent(
            r"""
            const fs = require('fs');
            const path = require('path');

            // Minimal DOM Mocking
            class MockElement {
                constructor(tagName = 'div') {
                    this.tagName = tagName.toUpperCase();
                    this.children = [];
                    this.childNodes = this.children;
                    this.classList = {
                        _classes: new Set(),
                        add(c) { this._classes.add(c); },
                        remove(c) { this._classes.delete(c); },
                        toggle(c, force) {
                            if (force === undefined) {
                                if (this._classes.has(c)) this._classes.delete(c);
                                else this._classes.add(c);
                            } else if (force) this._classes.add(c);
                            else this._classes.delete(c);
                        },
                        contains(c) { return this._classes.has(c); }
                    };
                    this.dataset = {};
                    this.attributes = {};
                    this.style = {};
                    this._listeners = {};
                    this.hidden = false;
                    this.disabled = false;
                    this.textContent = '';
                    this.title = '';
                    this.value = '';
                    this.scrollWidth = 0;
                    this.scrollLeft = 0;
                    this.isConnected = true;
                }
                appendChild(child) {
                    this.children.push(child);
                    child.parentElement = this;
                    return child;
                }
                append(...children) {
                    for (const c of children) this.appendChild(c);
                }
                replaceChildren(...children) {
                    this.children = [];
                    for (const c of children) this.appendChild(c);
                }
                remove() {
                    this.isConnected = false;
                    if (this.parentElement) {
                        const idx = this.parentElement.children.indexOf(this);
                        if (idx !== -1) this.parentElement.children.splice(idx, 1);
                    }
                }
                setAttribute(k, v) { this.attributes[k] = String(v); }
                getAttribute(k) { return this.attributes[k] || null; }
                hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); }
                contains(node) {
                    if (node === this) return true;
                    return this.children.some(child => child.contains(node));
                }
                closest() { return null; }
                focus() { document.activeElement = this; }
                addEventListener(evt, fn) {
                    if (!this._listeners[evt]) this._listeners[evt] = [];
                    this._listeners[evt].push(fn);
                }
                removeEventListener(evt, fn) {
                    const handlers = this._listeners[evt] || [];
                    this._listeners[evt] = handlers.filter(handler => handler !== fn);
                }
                dispatchEvent(event) {
                    const handlers = this._listeners[event.type] || [];
                    for (const h of handlers) h(event);
                    return true;
                }
                querySelector(selector) {
                    return this._query(selector);
                }
                querySelectorAll(selector) {
                    const results = [];
                    this._queryAll(selector, results);
                    return results;
                }
                _query(selector) {
                    const all = [];
                    this._queryAll(selector, all);
                    return all[0] || null;
                }
                _queryAll(selector, list) {
                    const match = (el) => {
                        if (selector.startsWith('[data-dir-title]') && el.dataset.dirTitle !== undefined) return true;
                        if (selector.startsWith('[data-dir-up]') && el.dataset.dirUp !== undefined) return true;
                        if (selector.startsWith('[data-dir-breadcrumb]') && el.dataset.dirBreadcrumb !== undefined) return true;
                        if (selector.startsWith('[data-dir-list]') && el.dataset.dirList !== undefined) return true;
                        if (selector.startsWith('[data-dir-current]') && el.dataset.dirCurrent !== undefined) return true;
                        if (selector.startsWith('[data-dir-selection-count]') && el.dataset.dirSelectionCount !== undefined) return true;
                        if (selector.startsWith('[data-dir-select-current]') && el.dataset.dirSelectCurrent !== undefined) return true;
                        if (selector.startsWith('[data-dir-confirm]') && el.dataset.dirConfirm !== undefined) return true;
                        if (selector.startsWith('[data-dir-close]') && el.dataset.dirClose !== undefined) return true;
                        if (selector.startsWith('[data-modal-close]') && el.dataset.modalClose !== undefined) return true;
                        if (selector.includes('[role="dialog"]') && el.getAttribute('role') === 'dialog') return true;
                        if (selector === '.settings-dir-dialog') return el.classList.contains('settings-dir-dialog');
                        return false;
                    };
                    for (const child of this.children) {
                        if (match(child)) list.push(child);
                        child._queryAll(selector, list);
                    }
                }
                set innerHTML(html) {
                    const dialog = new MockElement('div');
                    dialog.classList.add('settings-dir-dialog');
                    dialog.setAttribute('role', 'dialog');

                    const title = new MockElement('strong');
                    title.dataset.dirTitle = '';
                    const close = new MockElement('button');
                    close.dataset.dirClose = '';
                    close.dataset.modalClose = '';
                    const up = new MockElement('button');
                    up.dataset.dirUp = '';
                    const breadcrumb = new MockElement('nav');
                    breadcrumb.dataset.dirBreadcrumb = '';
                    const list = new MockElement('div');
                    list.dataset.dirList = '';
                    const current = new MockElement('span');
                    current.dataset.dirCurrent = '';
                    const count = new MockElement('span');
                    count.dataset.dirSelectionCount = '';
                    const selectCurrent = new MockElement('button');
                    selectCurrent.dataset.dirSelectCurrent = '';
                    const confirm = new MockElement('button');
                    confirm.dataset.dirConfirm = '';

                    dialog.append(title, close, up, breadcrumb, list, current, count, selectCurrent, confirm);
                    this.replaceChildren(dialog);
                }
            }

            class MockEvent {
                constructor(type, init = {}) {
                    this.type = type;
                    this.bubbles = init.bubbles || false;
                }
            }

            global.Event = MockEvent;
            global.CustomEvent = MockEvent;
            global.HTMLElement = MockElement;
            global.HTMLInputElement = MockElement;
            global.Headers = class { constructor() {} set() {} };
            global.MutationObserver = class { observe() {} disconnect() {} };
            global.document = {
                documentElement: new MockElement('html'),
                activeElement: null,
                getElementById(id) { return null; },
                createElement(tag) { return new MockElement(tag); },
                querySelector(sel) { return null; },
                querySelectorAll(sel) { return []; },
                removeEventListener() {},
                addEventListener() {},
                dispatchEvent() { return true; },
                body: new MockElement('body'),
            };
            global.window = global;
            global.addEventListener = () => {};
            global.removeEventListener = () => {};
            global.requestAnimationFrame = callback => { callback(); return 1; };
            global.cancelAnimationFrame = () => {};
            global.innerWidth = 1200;
            global.innerHeight = 800;
            global.localStorage = { getItem: () => null, setItem: () => null };
            global.matchMedia = () => ({ matches: false, addEventListener() {} });
            global.lucide = { createIcons() {} };

            // Load app.js
            const appJsCode = fs.readFileSync(path.join(__dirname, 'app/static/js/app.js'), 'utf-8');
            eval(appJsCode);

            const testResults = {};

            // TEST 1: Initial state at __roots__ should have selectCurrent disabled
            let selectedValue = null;
            const trigger = new MockElement('button');
            document.body.appendChild(trigger);
            trigger.focus();
            const picker1 = window.openGuangYaDirectoryPicker({
                trigger,
                rootId: '__roots__',
                rootName: '本机目录',
                allowRoot: false,
                fetchDirectory: async (id) => {
                    if (id === '__roots__') {
                        return [
                            { file_id: 'C:\\', name: 'C: (系统盘)', is_dir: true },
                            { file_id: 'D:\\', name: 'D: (数据盘)', is_dir: true },
                        ];
                    }
                    return [];
                },
                onSelect: (val) => { selectedValue = val; }
            });

            const btnSelectCurrent = picker1.modal.querySelector('[data-dir-select-current]');
            const pickerDialog = picker1.modal.querySelector('[role="dialog"]');
            const pickerTitle = picker1.modal.querySelector('[data-dir-title]');
            testResults.test1_initial_disabled = btnSelectCurrent.disabled;
            testResults.test1_labelled = pickerDialog.getAttribute('aria-labelledby') === pickerTitle.id;
            testResults.test1_initial_focus = document.activeElement === picker1.modal.querySelector('[data-dir-close]');
            testResults.test1_initial_title = btnSelectCurrent.title;

            // Trigger select current button click at __roots__
            const clickHandlers = btnSelectCurrent._listeners['click'] || [];
            clickHandlers.forEach(fn => fn());
            testResults.test1_click_roots_blocked = (selectedValue === null);

            // TEST 2: Navigate to C:\ and verify button enabled
            picker1.navigator.enter({ id: 'C:\\', name: 'C: (系统盘)' }).then(() => {
                testResults.test2_drive_disabled = btnSelectCurrent.disabled;
                testResults.test2_drive_title = btnSelectCurrent.title;

                // Click select current now
                clickHandlers.forEach(fn => fn());
                testResults.test2_selected_value = selectedValue;
                testResults.test2_focus_restored = document.activeElement === trigger;
                testResults.test2_modal_open_cleared = !document.body.classList.contains('modal-open');

                let pendingSignal = null;
                const picker2 = window.openGuangYaDirectoryPicker({
                    modalId: 'abortablePicker',
                    rootId: 'drive',
                    trigger,
                    fetchDirectory: (_id, {signal}) => {
                        pendingSignal = signal;
                        return new Promise(() => {});
                    },
                });
                picker2.close();
                testResults.test3_request_aborted = pendingSignal?.aborted === true;

                for (const [name, options] of Object.entries({
                    default: {},
                    logical: {allowLogicalRoot: true},
                    virtual: {allowLogicalRoot: true, rootId: '__roots__'},
                    disallowed: {allowLogicalRoot: true, allowRoot: false},
                    multiple: {allowLogicalRoot: true, multiple: true},
                })) {
                    let value = null;
                    const picker = window.openGuangYaDirectoryPicker({
                        ...options, fetchDirectory: async () => [], onSelect: item => { value = item; },
                    });
                    const button = picker.modal.querySelector('[data-dir-select-current]');
                    const disabled = button.disabled;
                    for (const handler of button._listeners.click || []) handler();
                    testResults[name] = {disabled, value};
                    picker.close();
                }

                // Output results as JSON
                console.log(JSON.stringify(testResults));
            });
            """
        )
        results = self._run_node_script(harness)
        self.assertTrue(results.get("test1_initial_disabled"))
        self.assertTrue(results.get("test1_labelled"))
        self.assertTrue(results.get("test1_initial_focus"))
        self.assertIn("虚拟根入口不可选", results.get("test1_initial_title", ""))
        self.assertTrue(results.get("test1_click_roots_blocked"))
        self.assertFalse(results.get("test2_drive_disabled"))
        self.assertEqual(results.get("test2_drive_title"), "")
        self.assertEqual(results.get("test2_selected_value", {}).get("id"), "C:\\")
        self.assertTrue(results.get("test2_focus_restored"))
        self.assertTrue(results.get("test2_modal_open_cleared"))
        self.assertTrue(results.get("test3_request_aborted"))
        for name in ("default", "virtual", "disallowed", "multiple"):
            with self.subTest(name=name):
                self.assertEqual(results[name], {"disabled": True, "value": None})
        self.assertEqual(results["logical"], {"disabled": False, "value": {"id": "0", "name": "根目录", "path": []}})

    def test_local_media_picker_preserves_abort_signal_and_accepts_only_container_paths(self):
        harness = textwrap.dedent(
            r"""
            const fs = require('fs');
            const assert = require('node:assert/strict');
            const source = fs.readFileSync('app/static/js/local-media.js', 'utf8');
            const wrapper = source.match(/    function openLocalDirectoryPicker\([\s\S]*?\n    }/);
            assert.ok(wrapper, '需要读取实际的本地目录选择器');
            const fixture = {id: '/media/library', name: 'library', is_dir: true};
            const controller = new AbortController();
            let capturedOptions;
            global.window = {
                openGuangYaDirectoryPicker(options) {
                    capturedOptions = options;
                }
            };
            const loader = new Function('api', wrapper[0] + '\nreturn openLocalDirectoryPicker;');
            const open = loader(async (url, {signal}) => {
                assert.equal(url, '/api/local-media/directories?path=__roots__');
                assert.equal(signal, controller.signal);
                return {directories: [fixture]};
            });
            const events = [];
            const input = {value: '', dispatchEvent(event) { events.push([event.type, event.bubbles]); }};
            open(input, null, '选择归档目录');
            assert.equal(capturedOptions.rootId, '__roots__');
            assert.equal(capturedOptions.allowRoot, false);
            for (const id of ['__roots__', '0', 'undefined', 'null', '[object object]', '//NAS/Media']) {
                assert.equal(capturedOptions.onSelect({id}), false);
            }
            assert.equal(input.value, '');
            assert.deepEqual(events, []);
            assert.equal(capturedOptions.onSelect(fixture), true);
            assert.equal(input.value, '/media/library');
            assert.deepEqual(events, [['input', true], ['change', true]]);
            (async () => {
                const directories = await capturedOptions.fetchDirectory('__roots__', {signal: controller.signal});
                assert.deepEqual(directories, [fixture]);
            })().catch((error) => {
                console.error(error);
                process.exitCode = 1;
            });
            """
        )
        self._run_node_script(harness)


if __name__ == "__main__":
    unittest.main()
