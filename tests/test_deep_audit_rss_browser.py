"""深审：真实浏览器验证RSS刷新与用户筛选交错；不访问后端或生产环境。"""
from __future__ import annotations

import shutil
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]


def extract(source, start, end):
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


@unittest.skipIf(sync_playwright is None, "未安装 Playwright")
class RssFilterRefreshBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        cls.playwright = cls.enterClassContext(sync_playwright())
        bundled = Path(cls.playwright.chromium.executable_path)
        executable = str(bundled) if bundled.is_file() else next(
            (path for name in ("google-chrome", "chromium", "chromium-browser")
             if (path := shutil.which(name))), None,
        )
        if not executable:
            raise unittest.SkipTest("未找到 Chrome/Chromium")
        cls.browser = cls.playwright.chromium.launch(
            executable_path=executable, headless=True, args=["--no-sandbox"],
        )
        cls.addClassCleanup(cls.browser.close)
        source = (ROOT / "app/templates/rss.html").read_text()
        cls.feedback_script = "\n".join((
            "window.alerts=[];window.feedbackResponse={};",
            "const appAlert=async value=>window.alerts.push(value);",
            "const appConfirm=async()=>true;",
            "const batchRequest=async()=>window.feedbackResponse;",
            "const rssApiJSON=async()=>window.feedbackResponse;",
            "const setRssButtonBusy=()=>{};const loadEntries=async()=>{};",
            extract(source, "function rssPartialRefreshNotice(", "\nfunction updateBatchbar"),
            extract(source, "async function batchDownload(trigger)", "\nasync function batchMark"),
            extract(source, "async function dlEntry(id,trigger)", "\ndocument.getElementById('f_method')"),
        ))
        cls.script = "\n".join((
            "let rssSubsController=null,rssSubsRequestId=0,subscriptions=[],rssSubsLoaded=false;",
            "window.pending=[]; const api=(_path, options)=>new Promise(resolve=>pending.push({resolve, options}));",
            "const updateStats=()=>{}; const appAlert=()=>{};",
            extract(source, "function lockRssListHeight(list)", "\nfunction animateRssStats"),
            extract(source, "function escapeHtml(value)", "\n// Smart parser"),
            extract(source, "function rssSkeleton(", "\nasync function updateStats"),
            extract(source, "async function loadSubs(", "\nfunction openSubForm"),
            "window.rows=[{id:1,name:'One',urls:'',enabled:true},{id:2,name:'Two',urls:'',enabled:true}];",
            "window.finish=(rows)=>pending.shift().resolve({ok:true,json:async()=>rows});",
        ))

    def page(self, width):
        context = self.browser.new_context(viewport={"width": width, "height": 900})
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.abort())
        page = context.new_page()
        page.set_content('<select id="filterSub"><option value="">全部订阅源</option></select><div id="subList"></div>')
        page.add_script_tag(content=self.script)
        page.evaluate("async()=>{const task=loadSubs();finish(rows);await task;}")
        return page

    def feedback_page(self):
        page = self.browser.new_page()
        self.addCleanup(page.close)
        page.set_content('<button id="trigger" type="button"></button>')
        page.add_script_tag(content=self.feedback_script)
        return page

    def test_user_filter_change_survives_five_delayed_background_refreshes(self):
        for width in (375, 1280):
            with self.subTest(width=width):
                page = self.page(width)
                page.select_option("#filterSub", "1")
                for index in range(5):
                    selected = "2" if index % 2 == 0 else "1"
                    page.evaluate("window.task=loadSubs();void 0;")
                    self.assertEqual(page.locator(".rss-sub-card").count(), 2)
                    self.assertEqual(page.locator(".subscription-skeleton").count(), 0)
                    page.select_option("#filterSub", selected)
                    before = page.locator("#filterSub").bounding_box()
                    page.evaluate("async()=>{finish(rows);await task;}")
                    self.assertEqual(page.locator("#filterSub").input_value(), selected)
                    self.assertEqual(page.locator("#filterSub").bounding_box(), before)
                page.close()

    def test_superseded_response_cannot_restore_old_filter_options(self):
        page = self.page(1280)
        page.select_option("#filterSub", "2")
        page.evaluate("window.old=loadSubs();window.latest=loadSubs();void 0;")
        page.evaluate("async()=>{pending[1].resolve({ok:true,json:async()=>[rows[1]]});await latest;}")
        page.evaluate("async()=>{pending[0].resolve({ok:true,json:async()=>[rows[0]]});await old;}")
        self.assertEqual(page.locator("#filterSub").input_value(), "2")
        self.assertEqual(page.locator("#filterSub option").count(), 2)
        self.assertEqual(page.locator(".rss-sub-card").count(), 1)

    def test_auto_download_control_matches_subscription_policy_and_enabled_state(self):
        page = self.page(375)
        page.evaluate("""async()=>{
            const task=loadSubs();
            finish([
                {id:1,name:'Manual',enabled:true,action:'subscribe'},
                {id:2,name:'Paused',enabled:false,action:'download'},
                {id:3,name:'Ready',enabled:true,action:'download'},
            ]);
            await task;
        }""")
        cards = page.locator(".rss-sub-card")
        for name, instruction in (
            ("Manual", "自动触发离线下载"),
            ("Paused", "启用订阅"),
        ):
            card = cards.filter(has_text=name)
            self.assertTrue(card.get_by_role("button", name="自动下载").is_disabled())
            self.assertIn(instruction, card.locator(".rss-sub-auto-hint").inner_text())
        ready = cards.filter(has_text="Ready")
        self.assertTrue(ready.get_by_role("button", name="自动下载").is_enabled())
        self.assertEqual(ready.locator(".rss-sub-auto-hint").count(), 0)

    def test_single_pending_is_neither_success_nor_failure(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{ok:false,status:'submitting',pending:true}};
            await dlEntry(1,document.querySelector('#trigger'));
        }""")
        alert = page.evaluate("window.alerts[0]")
        self.assertEqual(alert["title"], "正在提交，尚未确认受理")
        self.assertEqual(alert["type"], "warning")
        self.assertNotIn("成功", alert["title"])
        self.assertNotIn("失败", alert["title"])
        self.assertNotIn("qB", alert["message"])

    def test_partial_sources_warn_on_refresh_and_auto_download_without_hiding_results(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            const stats={total:2,new:1,skipped:0};
            const partial={...stats,partial:true,failed_sources:1};
            for(const refresh of [stats,partial]){
                window.feedbackResponse={stats:refresh};
                await refreshSub(1,document.querySelector('#trigger'));
                window.feedbackResponse={result:{refresh,downloaded:1}};
                await autoDl(1,document.querySelector('#trigger'));
            }
        }""")
        refreshed, downloaded, partial_refresh, partial_download = page.evaluate("window.alerts")
        for alert in (refreshed, downloaded):
            self.assertEqual(alert["type"], "success")
            self.assertNotIn("刷新失败", alert["message"])
        for alert in (partial_refresh, partial_download):
            self.assertEqual(alert["type"], "warning")
            self.assertIn("部分订阅源刷新失败", alert["title"])
            self.assertIn("1 个 RSS 源刷新失败", alert["message"])
            self.assertIn("重试刷新", alert["message"])
        self.assertIn("新增 1 条", partial_refresh["message"])
        self.assertIn("新增提交 1 条", partial_download["message"])

    def test_batch_pending_only_and_mixed_states_remain_unconfirmed(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{success_count:0,existing_count:0,unverified_count:0,failure_count:0,pending:[1],pending_count:1}};
            await batchDownload(document.querySelector('#trigger'));
            window.feedbackResponse={result:{success_count:1,existing_count:0,unverified_count:0,failure_count:1,pending:[2,3],pending_count:2}};
            await batchDownload(document.querySelector('#trigger'));
        }""")
        pending_only, mixed = page.evaluate("window.alerts")
        for alert in (pending_only, mixed):
            self.assertEqual(alert["title"], "正在提交，尚未确认受理")
            self.assertEqual(alert["type"], "warning")
            self.assertIn("正在提交，尚未确认受理", alert["message"])
            self.assertNotIn("qB", alert["message"])
        self.assertIn("正在提交，尚未确认受理 1 条", pending_only["message"])
        self.assertIn("新增提交 1 条", mixed["message"])
        self.assertIn("失败 1 条", mixed["message"])
        self.assertIn("正在提交，尚未确认受理 2 条", mixed["message"])

    def test_auto_download_reports_pending_alongside_known_results(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            const refresh={total:2,new:0,skipped:0};
            for(const result of [{pending:1},{pending:2,downloaded:1,failed:1}]){
                window.feedbackResponse={success:true,result:{refresh,...result}};
                await autoDl(1,document.querySelector('#trigger'));
            }
        }""")
        pending_only, mixed = page.evaluate("window.alerts")
        self.assertEqual((pending_only["type"], pending_only["title"]), ("warning", "正在提交，尚未确认受理"))
        self.assertIn("正在提交，尚未确认受理 1 条", pending_only["message"])
        self.assertEqual((mixed["type"], mixed["title"]), ("warning", "自动下载部分失败"))
        for fact in ("新增提交 1 条", "失败 1 条", "正在提交，尚未确认受理 2 条"):
            self.assertIn(fact, mixed["message"])

    def test_single_explicit_success_and_failure_keep_distinct_feedback(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{ok:true,status:'completed'}};
            await dlEntry(1,document.querySelector('#trigger'));
            window.feedbackResponse={result:{ok:false,status:'failed'}};
            await dlEntry(2,document.querySelector('#trigger'));
        }""")
        succeeded, failed = page.evaluate("window.alerts")
        self.assertEqual((succeeded["type"], succeeded["title"]), ("success", "下载已提交"))
        self.assertEqual((failed["type"], failed["title"]), ("error", "下载提交失败"))
        self.assertNotIn("qB", succeeded["message"] + failed["message"])

    def test_batch_explicit_success_and_failure_keep_generic_feedback(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{success_count:2,existing_count:0,unverified_count:0,failure_count:0}};
            await batchDownload(document.querySelector('#trigger'));
            window.feedbackResponse={result:{success_count:0,existing_count:0,unverified_count:0,failure_count:2}};
            await batchDownload(document.querySelector('#trigger'));
        }""")
        succeeded, failed = page.evaluate("window.alerts")
        self.assertEqual((succeeded["type"], succeeded["title"]), ("success", "批量提交完成"))
        self.assertEqual((failed["type"], failed["title"]), ("error", "批量提交失败"))
        self.assertIn("失败 2 条", failed["message"])
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{success_count:1,existing_count:0,unverified_count:0,failure_count:1}};
            await batchDownload(document.querySelector('#trigger'));
        }""")
        partial = page.evaluate("window.alerts.at(-1)")
        self.assertEqual((partial["type"], partial["title"]), ("warning", "批量提交部分失败"))
        self.assertIn("新增提交 1 条", partial["message"])
        self.assertIn("失败 1 条", partial["message"])
        for alert in (succeeded, partial, failed):
            self.assertNotIn("qB", alert["message"])
            self.assertIn("已存在", alert["message"])

    def test_guangya_existing_results_use_generic_wording(self):
        page = self.feedback_page()
        page.evaluate("""async()=>{
            window.feedbackResponse={result:{ok:true,existing:true,method:'guangya'}};
            await dlEntry(1,document.querySelector('#trigger'));
            window.feedbackResponse={result:{success_count:0,existing_count:1,unverified_count:0,failure_count:0,existing:[{method:'guangya'}]}};
            await batchDownload(document.querySelector('#trigger'));
        }""")
        single, batch = page.evaluate("window.alerts")
        self.assertEqual(single["title"], "资源已存在")
        self.assertIn("相同资源已经存在", single["message"])
        self.assertEqual(batch["type"], "success")
        self.assertIn("已存在 1 条", batch["message"])
        self.assertNotIn("qB", single["message"] + batch["message"])
