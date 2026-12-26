from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from urllib.parse import urlsplit

try:
    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser dependency
    ChoiceLoader = DictLoader = Environment = FileSystemLoader = None
    sync_playwright = None


ROOT = Path(__file__).resolve().parents[1]
BASE_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="{{ static_url('css/main.css') }}"><title>{% block title %}{% endblock %}</title></head>
<body><main><div class="content">{% block content %}{% endblock %}</div></main>
<script>
window.renderLucideIcons=()=>{};
window.appConfirm=async options=>{window.__confirmCalls.push(options);return window.__confirmAnswer;};
window.createAppModal=(modal,options={})=>{
  const close=()=>{modal.hidden=true;};
  const requestClose=reason=>options.onRequestClose?options.onRequestClose({reason,close}):close();
  modal.querySelectorAll('[data-modal-close]').forEach(button=>button.addEventListener('click',()=>requestClose('control')));
  modal.addEventListener('click',event=>{if(event.target===modal)requestClose('backdrop');});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!modal.hidden)requestClose('escape');});
  return {open(){modal.hidden=false;},close};
};
</script>{% block scripts %}{% endblock %}</body></html>"""

ROWS = [
    {
        "id": 10, "record_key": "guangya:10", "version": 4,
        "media_type": "unknown", "tmdb_id": "wrong-old-id",
        "origin": "guangya", "origin_label": "光鸭整理", "source_label": "媒体源 A",
        "original_path": "/incoming/series", "original_name": "Series.S01E02.mkv",
        "status": "manual", "actions": {"batch": True, "detail": True},
    },
    {
        "id": 11, "record_key": "guangya:11", "version": 7,
        "media_type": "movie", "tmdb_id": "",
        "origin": "guangya", "origin_label": "光鸭整理", "source_label": "媒体源 B",
        "original_path": "/incoming/series", "original_name": "Series.S02E07.mkv",
        "status": "failed", "actions": {"batch": True, "detail": True},
    },
]

CANDIDATES = [
    {"tmdb_id": "111", "external_id": "111", "provider": "tmdb", "media_type": "tv", "title": "候选 A", "year": 2023, "score": 0.91},
    {"tmdb_id": "222", "external_id": "222", "provider": "tmdb", "media_type": "tv", "title": "候选 B", "year": 2024, "score": 0.89},
]


def _preview(candidate_id: str, *, errors: bool = False) -> dict:
    digest = f"digest-{candidate_id}"
    items = []
    for row, season, episode in zip(ROWS, (1, 2), (2, 7)):
        item: dict = {"log_id": row["id"], "original_name": row["original_name"]}
        if errors:
            item["error"] = f"与日志 #{ROWS[1 if row['id'] == 10 else 0]['id']} 的来源标题不匹配"
        else:
            item.update({
                "target_path": f"Series/Correct/Season {season}",
                "file_name": f"Correct - S{season:02d}E{episode:02d}.mkv",
                # 故意与 target_path 不同，确认 UI 使用正式字段而非 media_dir。
                "media_dir": "Series/Correct",
                "season": season,
                "episode": episode,
                "match": {"tmdb_id": candidate_id, "title": "正确作品", "year": "2024", "media_type": "tv"},
            })
        items.append(item)
    return {
        "items": items,
        "errors": ([{"log_id": row["id"], "error": items[index]["error"]} for index, row in enumerate(ROWS)] if errors else []),
        "can_execute": not errors,
        "preview_digest": "" if errors else digest,
    }


API_FIXTURE = r"""
window.__apiCalls=[];
window.__confirmCalls=[];
window.__confirmAnswer=true;
window.__pendingPreviews=[];
window.__pendingSinglePreviews=[];
window.__pendingDetails=[];
window.__pendingTaskStatuses=[];
window.__pendingTimelines=[];
window.__testConfig=window.__testConfig||{};
const jsonResponse=(body,status=200)=>({ok:status>=200&&status<300,status,json:async()=>body});
const detailFor=id=>{
  const nsfw=Boolean(window.__testConfig.nsfw);
  const allowed=id==='11'&&window.__testConfig.detail11Reorganize===false
    ? {search:true,preview:true,reorganize:false,return_to_source:true,revert:true,delete:true}
    : {search:true,preview:true,reorganize:true,return_to_source:true,revert:true,delete:true};
  const skipped=window.__testConfig.skippedIds?.includes(Number(id));
  allowed.skip=Boolean(window.__testConfig.detailSkip)&&!skipped;
  return {
    id:Number(id),version:id==='10'?4:7,status:skipped?'skipped':'manual',title:'旧识别标题',year:2020,
    media_type:'unknown',provider:nsfw?'metatube':'tmdb',tmdb_id:'wrong-old-id',
    original_name:'Series.S01E02.mkv',original_path:'/incoming/series',
    safety_notice:nsfw?'NSFW 专用来源 · 仅 MetaTube / 清洗标题':'' ,
    recognition:nsfw
      ? {provider:'metatube',label:'MetaTube',nsfw_only:true,query_placeholder:'输入番号'}
      : {provider:'tmdb',label:'TMDB',nsfw_only:false,query_placeholder:'输入片名或剧名'},
    release_parse:{media_type:'tv',effective_position:{season:1,episode:2}},
    allowed_actions:allowed,
    items:[{file_id:'f'+id,role:'video',current_name:'Series.S01E02.mkv',original_name:'Series.S01E02.mkv',current_parent_id:'p',status:'success'}],
    operations:[],delete_audits:[],related_logs:window.__testConfig.relatedLogsById?.[id]||[],
    ...window.__testConfig.detailOverrides,
  };
};
window.__releasePreview=id=>{
  const index=window.__pendingPreviews.findIndex(entry=>entry.id===String(id));
  if(index<0)return false;
  const [entry]=window.__pendingPreviews.splice(index,1);
  entry.resolve(jsonResponse(window.__testConfig.previewById?.[entry.id]||window.__testConfig.preview||{}));
  return true;
};
window.__releaseSinglePreview=id=>{
  const index=window.__pendingSinglePreviews.findIndex(entry=>entry.id===String(id));
  if(index<0)return false;
  const [entry]=window.__pendingSinglePreviews.splice(index,1);
  entry.resolve(entry.response);
  return true;
};
window.__releaseTaskStatus=(taskId,task)=>{
  const index=window.__pendingTaskStatuses.findIndex(entry=>entry.taskId===String(taskId));
  if(index<0)return false;
  const [entry]=window.__pendingTaskStatuses.splice(index,1);
  entry.resolve(jsonResponse({id:String(taskId),...task}));
  return true;
};
window.fetch=async(input,options={})=>{
  const url=new URL(typeof input==='string'?input:input.url,location.href);
  const method=String(options.method||'GET').toUpperCase();
  let body={};
  try{body=options.body?JSON.parse(options.body):{};}catch{}
  const taskId=url.searchParams.get('task_id');
  window.__apiCalls.push({path:url.pathname,method,body,taskId,page:url.searchParams.get('page'),confirmationId:url.searchParams.get('confirmation_id')});
  const config=window.__testConfig;
  if(url.pathname==='/api/logs/overview'&&config.overviewError)return jsonResponse({error:config.overviewError},503);
  if(url.pathname==='/api/logs/overview')return jsonResponse({timeline:{success:0,failed:0,skipped:0,reverted:0}});
  if(url.pathname==='/api/logs/organize/timeline'){
    const page=Number(url.searchParams.get('page'))||1;
    if(config.timelineError)return jsonResponse({error:config.timelineError},503);
    const items=config.rowsByPage?.[page]||config.rows||[];
    const response=jsonResponse({items,page,pages:config.rowsByPage?Object.keys(config.rowsByPage).length:1,total:config.rowsByPage?Object.values(config.rowsByPage).flat().length:items.length});
    if(config.holdTimeline)return new Promise(resolve=>window.__pendingTimelines.push(()=>resolve(response)));
    return response;
  }
  const detail=url.pathname.match(/^\/api\/logs\/organize\/(\d+)$/);
  if(detail&&method==='GET'){
    if((config.holdDetailIds||[]).includes(detail[1]))return new Promise(resolve=>window.__pendingDetails.push(()=>resolve(jsonResponse(detailFor(detail[1])))));
    return jsonResponse(detailFor(detail[1]));
  }
  if(detail&&method==='DELETE')return jsonResponse({task_id:'single-task'});
  if(url.pathname.endsWith('/recognition/search')&&method==='POST'){
    const candidates=config.nsfw
      ? (config.nsfwCandidates||[{external_id:'ABC-123',provider:'metatube',media_type:'movie',title:'成人候选',year:2024,score:0.9}])
      : (config.candidates||[]);
    return jsonResponse({candidates});
  }
  if(url.pathname==='/api/logs/organize/batch/preview'&&method==='POST'){
    const id=String(body.candidate?.tmdb_id||body.candidate?.external_id||'');
    if((config.holdPreviewIds||[]).includes(id))return new Promise(resolve=>window.__pendingPreviews.push({id,resolve}));
    const result=config.previewById?.[id]||config.preview||{};
    return jsonResponse(result);
  }
  if(url.pathname==='/api/logs/organize/batch'&&method==='POST')return jsonResponse({task_id:'batch-task'});
  if(url.pathname==='/api/logs/organize/batch/skip'&&method==='POST'){
    const items=body.log_ids.map(id=>(config.skipFailIds||[]).includes(id)?{log_id:id,skipped:false,error:'该日志没有可跳过的待确认组'}:{log_id:id,skipped:true});
    config.skippedIds=[...(config.skippedIds||[]),...items.filter(item=>item.skipped).map(item=>item.log_id)];
    for(const row of config.rows||[])if(config.skippedIds.includes(row.id))row.status='skipped';
    const skipped=items.filter(item=>item.skipped).length;
    return jsonResponse({items,skipped,failed:items.length-skipped});
  }
  if(url.pathname==='/api/guangya/organize/status'&&method==='GET'){
    if(!taskId)return jsonResponse({error:'task_id is required'},400);
    if((config.holdTaskIds||[]).includes(taskId))return new Promise(resolve=>window.__pendingTaskStatuses.push({taskId,resolve}));
    const single=taskId==='single-task';
    const status=single?(config.singleTaskStatus||config.taskStatus||'completed'):(config.taskStatus||'completed');
    const result=single?(config.singleTaskResult||{success:true,warnings:[]}):(config.taskResult||{success:true,action:'reorganize',requested:2,completed:[],failed:[],warnings:[]});
    return jsonResponse({id:taskId,status,message:single?(config.singleTaskMessage||''):(config.taskMessage||''),error:single?(config.singleTaskError||''):(config.taskError||''),result});
  }
  if(/\/reorganize\/preview$/.test(url.pathname)&&method==='POST'){
    if((config.singlePreviewFailures||[]).length)return jsonResponse({error:config.singlePreviewFailures.shift()},422);
    const logId=url.pathname.match(/^\/api\/logs\/organize\/(\d+)\/reorganize\/preview$/)?.[1];
    const response=jsonResponse({target_path:'Series/Correct',media_dir:'Series',file_name:'Correct.mkv',items:[],
      version:detailFor(logId).version,preview_digest:'single-digest-'+body.external_id,...config.singlePreview});
    if(logId&&(config.holdSinglePreviewIds||[]).includes(logId))return new Promise(resolve=>window.__pendingSinglePreviews.push({id:logId,response,resolve}));
    return response;
  }
  if(/\/reorganize$/.test(url.pathname)&&method==='POST'){window.__activeTask='single-task';return jsonResponse({task_id:'single-task'});}
  return jsonResponse({error:'unmatched test API fixture: '+method+' '+url.pathname},404);
};
"""


@unittest.skipIf(sync_playwright is None or Environment is None, "未安装 Playwright/Jinja2")
class LogsBrowserCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        cls.playwright = sync_playwright().start()
        executable = next((shutil.which(name) for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser") if shutil.which(name)), None)
        options: dict = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if executable:
            options["executable_path"] = executable
        try:
            cls.browser = cls.playwright.chromium.launch(**options)
        except Exception as error:
            cls.playwright.stop()
            raise unittest.SkipTest(f"无法启动隔离 Chromium：{error}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        assert ChoiceLoader is not None and DictLoader is not None and FileSystemLoader is not None
        loader = ChoiceLoader([
            DictLoader({"base.html": BASE_TEMPLATE}),
            FileSystemLoader(str(ROOT / "app/templates")),
        ])
        assert Environment is not None
        environment = Environment(loader=loader, autoescape=True)
        self.html = environment.get_template("logs.html").render(static_url=lambda path: "/static/" + path)
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        preview = _preview("8801")
        default_task = {
            "success": True, "action": "reorganize", "requested": 2,
            "completed":[{"log_id":10,"result":{"file_name":"done-10.mkv"}},{"log_id":11,"result":{"file_name":"done-11.mkv"}}],
            "failed":[],"warnings":[],
        }
        config = {
            "rows": ROWS, "candidates": CANDIDATES, "preview": preview,
            "previewById": {"8801": preview, "111": _preview("111"), "222": _preview("222")},
            "taskResult": default_task,
        }
        self.page.add_init_script(script="window.__testConfig=" + json.dumps(config, ensure_ascii=False) + ";\n" + API_FIXTURE)
        self.page.route("**/*", self._serve_local_page)
        self.page.goto("http://mediaflux.test/logs", wait_until="domcontentloaded")
        self.page.wait_for_function("() => window.__apiCalls?.some(call => call.path === '/api/logs/organize/timeline')")

    def tearDown(self):
        self.page.close()
        self.assertEqual(self.errors, [])

    def _serve_local_page(self, route):
        path = urlsplit(route.request.url).path
        if path == "/logs":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html)
        elif path == "/static/js/logs.js":
            route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=(ROOT / "app/static/js/logs.js").read_text(encoding="utf-8"))
        elif path == "/static/css/main.css":
            route.fulfill(status=200, content_type="text/css; charset=utf-8", body=(ROOT / "app/static/css/main.css").read_text(encoding="utf-8"))
        else:
            route.abort()


class LogsBatchCorrectionBrowserTests(LogsBrowserCase):
    def test_deep_link_selects_its_panel_before_the_main_script(self):
        self.page.route("**/static/js/logs.js", lambda route: route.abort())
        for fragment, panel, button in (('runtime', 'runtimePanel', 'tabRuntime'),
                                        ('scrape', 'organizePanel', 'tabOrganize')):
            with self.subTest(fragment=fragment):
                self.page.goto(f"http://mediaflux.test/logs?initial={fragment}#{fragment}")
                self.assertTrue(self.page.locator(f'#{panel}').is_visible())
                self.assertEqual(self.page.locator('.tab-bar .active').get_attribute('id'), button)
                self.assertEqual(self.page.locator('.logs-panel:visible').count(), 1)
                self.assertTrue(self.page.url.endswith('#runtime' if fragment == 'runtime' else '#organize'))

    def enable_batch_delete_fixture(self, task_status='completed', task_result=None, *, rows=None):
        if rows is None:
            rows = [{**row, "status": "skipped", "error": "未识别，跳过整理"} for row in ROWS]
        self.page.evaluate("""([rows, taskStatus, taskResult]) => Object.assign(window.__testConfig, {
            rows, taskStatus, taskResult,
        })""", [rows, task_status, task_result if task_result is not None else {
            "success": True, "action": "delete", "requested": len(rows),
            "completed": [{"log_id": row["id"], "result": {"deleted": 2}} for row in rows],
            "deleted": len(rows) * 2, "empty_dirs_cleaned": 1, "failed": [], "warnings": [],
        }])
        self.page.evaluate("() => loadOrganize(1)")

    def use_real_confirmation(self):
        # 使用项目真实弹窗和事件处理；接口仍隔离，测试不访问网盘。
        self.page.evaluate("""markup => {
            const base=new DOMParser().parseFromString(markup,'text/html');
            document.body.appendChild(base.getElementById('appConfirmModal'));
        }""", (ROOT / "app/templates/base.html").read_text(encoding="utf-8"))
        self.page.add_script_tag(path=str(ROOT / "app/static/js/app.js"))
        self.page.evaluate("""() => {
            const confirm=window.appConfirm;
            window.appConfirm=options=>{window.__confirmCalls.push(options);return confirm(options);};
        }""")

    def confirm_batch_delete(self):
        self.page.locator('#organizeBatchDeleteBtn').click()
        self.page.locator('#appConfirmModal').wait_for(state='visible')
        self.assertTrue(self.page.locator('#appConfirmSubmit').is_disabled())
        self.page.locator('#appConfirmVerifyInput').fill('delete')
        self.assertTrue(self.page.locator('#appConfirmSubmit').is_disabled())
        self.page.locator('#appConfirmVerifyInput').fill('DELETE')
        self.page.locator('#appConfirmSubmit').click()
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.includes('批次完成')")
        return self.page.locator('#organizeBatchState')

    def run_batch_delete(self):
        self.page.locator('.organize-row-select').nth(0).check()
        self.page.locator('.organize-row-select').nth(1).check()
        self.page.locator('#organizeBatchDeleteBtn').click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/logs/organize/batch' && call.method === 'POST')")
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.includes('批次完成')")
        return self.page.locator('#organizeBatchState')

    def test_overview_failure_survives_later_timeline_success_until_retry(self):
        refresh = self.page.locator("#refreshLogsBtn")
        state = self.page.locator("#lastRefresh")
        self.page.evaluate("Object.assign(window.__testConfig, {overviewError:'概览暂时不可用', holdTimeline:true})")
        refresh.click()
        self.page.wait_for_function("document.querySelector('#lastRefresh').textContent.includes('概览暂时不可用') && window.__pendingTimelines.length")
        self.page.evaluate("window.__pendingTimelines.shift()()")
        self.page.wait_for_function("!document.querySelector('#refreshLogsBtn').disabled")
        self.assertIn("概览暂时不可用", state.inner_text())
        self.assertEqual(self.page.locator(".organize-row-select").count(), len(ROWS))

        self.page.evaluate("Object.assign(window.__testConfig, {overviewError:'', holdTimeline:false, timelineError:'明细暂时不可用'})")
        refresh.click()
        self.page.wait_for_function("document.querySelector('#lastRefresh').textContent.includes('明细暂时不可用')")
        self.page.wait_for_function("!document.querySelector('#refreshLogsBtn').disabled")
        self.assertNotIn("概览暂时不可用", state.inner_text())
        self.assertEqual(self.page.locator(".organize-row-select").count(), len(ROWS))

        self.page.evaluate("Object.assign(window.__testConfig, {timelineError:'', rows:[]})")
        refresh.click()
        self.page.wait_for_function("document.querySelector('#organizePageInfo').textContent === '共 0 条'")
        self.assertIn("暂无整理日志", self.page.locator("#organizeList").inner_text())
        self.assertIn("更新于", state.inner_text())
        self.assertNotIn("暂时不可用", state.inner_text())
        self.assertNotIn("暂时不可用", state.get_attribute("title") or "")

    def test_next_page_after_failed_read_retries_from_visible_logs(self):
        rows = [{**ROWS[0], "id": i, "record_key": f"guangya:{i}"} for i in range(1, 42)]
        self.page.evaluate("pages => window.__testConfig.rowsByPage = pages",
                           {1: rows[:20], 2: rows[20:40], 3: rows[40:]})
        self.page.locator(".logs-search-btn").click()
        page_info = self.page.locator("#organizePageInfo")
        self.page.wait_for_function("document.querySelector('#organizePageInfo').textContent.includes('第 1 / 3 页')")
        selection = self.page.locator('.organize-row-select[data-key="guangya:1"]')
        selection.check()
        self.page.evaluate("window.__testConfig.timelineError = '时间线暂时不可用'")
        next_page = self.page.locator("#organizeNext")
        next_page.click()
        self.page.wait_for_function("document.querySelector('#lastRefresh').textContent.includes('时间线暂时不可用')")
        self.assertEqual(page_info.inner_text(), "共 41 条 · 第 1 / 3 页")
        self.assertTrue(selection.is_checked())

        self.page.evaluate("delete window.__testConfig.timelineError")
        next_page.click()
        self.page.wait_for_function("document.querySelector('#lastRefresh').textContent.startsWith('更新于')")
        self.assertEqual(page_info.inner_text(), "共 41 条 · 第 2 / 3 页")
        self.assertEqual(self.page.locator(".organize-row-select").first.get_attribute("data-key"), "guangya:21")
        self.assertEqual(self.page.locator(".organize-row-select:checked").count(), 0)
        pages = [call["page"] for call in self.calls() if call["path"] == "/api/logs/organize/timeline"]
        self.assertEqual(pages[-3:], ["1", "2", "2"])

    def test_recycled_status_is_consistent_in_filter_list_and_detail(self):
        self.page.evaluate("""async () => {
            const item={file_id:'recycled-video',role:'video',current_name:'Example.mkv',status:'deleted'};
            Object.assign(window.__testConfig, {
                rows:[{...window.__testConfig.rows[0],status:'deleted',raw_status:'deleted'}],
                detailOverrides:{status:'deleted',items:[item],allowed_actions:{}},
            });
            await loadOrganize(1);
        }""")
        self.page.select_option('#orgStatus', 'deleted')
        self.assertEqual(self.page.locator('#orgStatus option:checked').inner_text(), '已移入回收站')
        row = self.page.locator('#organizeList tr')
        self.assertEqual(row.locator('.status-pill.done').inner_text(), '已移入回收站')
        self.assertEqual(row.locator('.status-pill.failed').count(), 0)
        row.locator('.detail-btn').click()
        self.page.wait_for_function("() => document.getElementById('organizeDetailSubtitle').textContent.includes('已移入回收站')")
        for selector in ('#organizeDetailSubtitle .organize-detail-status-badge',
                         '#organizeDetailSummary .organize-flow-status-pill',
                         '#organizeDetailItems .status-pill'):
            self.assertEqual(self.page.locator(selector + '.done').inner_text(), '已移入回收站')
        self.assertEqual(self.page.locator('#organizeDetailModal .failed').count(), 0)

    def test_clear_freezes_filters_across_confirmation_and_disables_duplicate_submit(self):
        self.page.select_option('#orgOrigin', 'guangya')
        self.page.select_option('#orgStatus', 'failed')
        self.page.fill('#orgKeyword', '  Exact title  ')
        self.page.evaluate("""() => {
            window.appConfirm = options => {window.__confirmCalls.push(options); return new Promise(resolve=>window.__confirmClear=resolve);};
            const oldApi=window.api;
            window.api=(url,options={})=>options.method==='DELETE'
                ? new Promise(resolve=>{window.__clearBody=JSON.parse(options.body);window.__finishClear=resolve;})
                : oldApi(url,options);
        }""")
        button = self.page.locator('#clearOrganizeLogsBtn')
        size = button.bounding_box()
        button.click()
        self.assertTrue(button.is_disabled())
        self.assertEqual(button.bounding_box(), size)
        self.assertIn('光鸭整理 · 失败 · 关键词：Exact title', self.page.evaluate('window.__confirmCalls.at(-1).message'))
        self.page.evaluate("""() => {
            document.getElementById('orgOrigin').value='all';
            document.getElementById('orgStatus').value='';
            document.getElementById('orgKeyword').value='changed';
            window.__confirmClear(true);
        }""")
        self.page.wait_for_function('() => Boolean(window.__clearBody)')
        self.assertEqual(self.page.evaluate('window.__clearBody'), {
            'confirm': 'CLEAR', 'origin': 'guangya', 'status': 'failed', 'q': 'Exact title',
        })
        self.assertTrue(button.is_disabled())
        self.page.evaluate("window.__finishClear({ok:true,json:async()=>({deleted:205,skipped_busy:1})})")
        self.page.wait_for_function("() => !document.getElementById('clearOrganizeLogsBtn').disabled")
        self.assertIn('已清理 205 条', self.page.locator('#organizeBatchState').inner_text())
        self.assertIn('保留 1 条', self.page.locator('#organizeBatchState').inner_text())

    def test_clear_cancel_and_failed_request_leave_rows_and_selection_intact(self):
        self.page.locator('.organize-row-select').first.check()
        before = self.page.locator('#organizeList').inner_html()
        self.page.evaluate('window.__confirmAnswer=false')
        self.page.locator('#clearOrganizeLogsBtn').click()
        self.assertFalse(any(call['method']=='DELETE' for call in self.calls()))
        self.assertTrue(self.page.locator('.organize-row-select').first.is_checked())
        self.page.evaluate("""() => {
            window.__confirmAnswer=true;
            window.appAlert=async options=>{window.__clearError=options.message;};
            const oldApi=window.api;
            window.api=(url,options={})=>options.method==='DELETE'
                ? Promise.resolve({ok:false,json:async()=>({error:'test failure'})}) : oldApi(url,options);
        }""")
        self.page.locator('#clearOrganizeLogsBtn').click()
        self.page.wait_for_function("() => window.__clearError==='test failure'")
        self.assertEqual(self.page.locator('#organizeList').inner_html(), before)
        self.assertTrue(self.page.locator('.organize-row-select').first.is_checked())
        self.assertFalse(self.page.locator('#clearOrganizeLogsBtn').is_disabled())

    def select_two_and_open(self):
        self.page.locator(".organize-row-select").nth(0).check()
        self.page.locator(".organize-row-select").nth(1).check()
        self.page.locator("#organizeBatchRenameBtn").click()
        self.page.locator("#organizeDetailModal").wait_for(state="visible")
        self.page.wait_for_function("() => document.getElementById('organizeCorrectionPanel') && !document.getElementById('organizeCorrectionPanel').hidden")

    def calls(self):
        return self.page.evaluate("() => window.__apiCalls")

    def batch_previews(self):
        return [call for call in self.calls() if call["path"] == "/api/logs/organize/batch/preview"]

    def execute_calls(self):
        return [call for call in self.calls() if call["path"] == "/api/logs/organize/batch" and call["method"] == "POST"]

    def prepare_numeric_preview(self, tmdb_id="8801"):
        self.select_two_and_open()
        self.page.locator("#organizeTmdbQuery").fill(tmdb_id)
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator("#organizeBatchExecuteBtn:not([disabled])").wait_for()

    def prepare_single_preview(self):
        self.page.locator(".detail-btn").first.click()
        self.page.locator("#organizeDetailModal").wait_for(state="visible")
        self.page.locator("#organizeTmdbQuery").fill("正确作品")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()

    def single_previews(self):
        return [call for call in self.calls() if call["path"].endswith("/reorganize/preview")]

    def open_single_candidates(self):
        self.page.locator(".detail-btn").first.click()
        self.page.locator("#organizeDetailModal").wait_for(state="visible")
        self.page.locator("#organizeTmdbQuery").fill("正确作品")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").first.wait_for()

    def test_single_execute_requires_current_successful_preview(self):
        self.page.evaluate("() => window.__testConfig.singlePreviewFailures=['单条预览失败']")
        self.open_single_candidates()
        execute = self.page.locator("#organizeReorganizeBtn")
        self.assertTrue(execute.is_disabled())
        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeOperationState").filter(has_text="单条预览失败").wait_for()
        self.assertTrue(execute.is_disabled())
        execute.click(force=True)
        self.assertFalse(any(call["path"].endswith("/reorganize") and call["method"] == "POST" for call in self.calls()))

        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()
        self.assertTrue(execute.is_enabled())
        execute.click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/logs/organize/10/reorganize')")
        action = next(call for call in self.calls() if call["path"] == "/api/logs/organize/10/reorganize")
        self.assertEqual(action["body"]["tmdb_id"], "111")
        self.assertNotIn("season", action["body"])

    def test_nsfw_single_correction_submits_metatube_identity_only_after_valid_preview(self):
        self.page.evaluate("""() => Object.assign(window.__testConfig, {
            nsfw:true,
            nsfwCandidates:[{external_id:'JavBus:SSNI-596',provider:'metatube',media_type:'movie',title:'SSNI-596 归档测试',year:2019,score:1}],
            singlePreviewFailures:['MetaTube 详情格式无效'],
        })""")
        self.page.locator('.detail-btn').first.click()
        self.page.locator('#organizeTmdbQuery').fill('SSNI-596C.mp4')
        self.page.locator('#organizeTmdbSearchBtn').click()
        candidate = self.page.locator('.organize-candidate').first
        candidate.click()
        self.page.locator('#organizeOperationState').filter(has_text='MetaTube 详情格式无效').wait_for()
        self.assertTrue(self.page.locator('#organizeReorganizeBtn').is_disabled())
        self.assertTrue(self.page.locator('#organizePositionFields').is_hidden())
        candidate.click()
        self.page.locator('#organizeReorganizeBtn:not([disabled])').wait_for()
        self.page.locator('#organizeReorganizeBtn').click()
        self.page.wait_for_function("() => window.__apiCalls.some(c => c.path === '/api/logs/organize/10/reorganize')")
        payload = next(c['body'] for c in self.calls() if c['path'] == '/api/logs/organize/10/reorganize')
        self.assertEqual((payload['provider'], payload['external_id'], payload['tmdb_id']), ('metatube', 'JavBus:SSNI-596', ''))
        self.assertNotIn('season', payload)
        self.assertNotIn('episode', payload)

    def test_single_search_reset_and_season_debounce_revoke_preview(self):
        self.page.evaluate("window.__testConfig.detailOverrides = {season: 1, episode: 9}")
        self.prepare_single_preview()
        execute = self.page.locator("#organizeReorganizeBtn")
        self.assertTrue(execute.is_enabled())
        self.page.locator("#organizeTmdbQuery").fill("正确作品 2")
        self.assertTrue(execute.is_disabled())
        self.assertTrue(self.page.locator("#organizeNamingPreview").evaluate("el => el.hidden"))
        self.assertEqual(self.page.locator(".organize-candidate").count(), 0)
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.assertFalse(self.page.locator(".organize-candidate.selected").count())
        self.assertTrue(execute.is_disabled())
        self.assertTrue(self.page.locator("#organizeNamingPreview").evaluate("el => el.hidden"))

        self.page.locator("#organizeTmdbType").select_option("tv")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").nth(1).click()
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()
        self.assertTrue(execute.is_enabled())
        self.assertNotIn("season", self.single_previews()[-1]["body"])
        self.assertNotIn("episode", self.single_previews()[-1]["body"])
        self.page.locator("#organizeSeasonOverride").fill("3")
        self.assertTrue(execute.is_disabled())
        execute.click(force=True)
        self.assertFalse(any(call["path"].endswith("/reorganize") and call["method"] == "POST" for call in self.calls()))
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()
        self.assertTrue(execute.is_enabled())
        latest = self.single_previews()[-1]["body"]
        self.assertEqual(latest["tmdb_id"], "222")
        self.assertEqual(latest["season"], 3)
        self.assertNotIn("episode", latest)
        self.page.locator("#organizeTmdbType").select_option("movie")
        self.assertTrue(execute.is_disabled())
        self.assertTrue(self.page.locator("#organizeNamingPreview").evaluate("el => el.hidden"))

    def test_single_search_rejects_old_candidates_during_and_after_a_new_query(self):
        self.page.evaluate("window.__testConfig.detailOverrides = {media_type:'tv', season:1, episode:9}")
        self.prepare_single_preview()
        self.page.evaluate("""() => {
            const send=window.api;
            window.api=async (...args) => {
                if (!args[0].endsWith('/recognition/search')) return send(...args);
                return new Promise(resolve => {
                    window.finishOrganizeSearch=() => resolve(new Response(JSON.stringify({candidates:[
                        {tmdb_id:'333',external_id:'333',provider:'tmdb',media_type:'tv',title:'候选 C',year:2025},
                    ]}), {status:200}));
                });
            };
        }""")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.wait_for_function("typeof window.finishOrganizeSearch === 'function'")
        self.assertEqual(self.page.locator(".organize-candidate:enabled").count(), 0)
        self.page.locator("#organizeTmdbQuery").fill("新的搜索词")
        self.page.locator("#organizeSeasonOverride").fill("2")
        self.page.evaluate("() => { window.finishOrganizeSearch(); window.finishOrganizeSearch=null; }")
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.locator(".organize-candidate").count(), 0)
        self.assertTrue(self.page.locator("#organizeReorganizeBtn").is_disabled())
        self.assertEqual([call["body"]["tmdb_id"] for call in self.single_previews()], ["111"])

        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.wait_for_function("typeof window.finishOrganizeSearch === 'function'")
        self.page.evaluate("() => window.finishOrganizeSearch()")
        self.page.get_by_role("button", name="候选 C", exact=False).click()
        self.page.locator("#organizeReorganizeBtn:not([disabled])").wait_for()
        self.assertEqual(self.single_previews()[-1]["body"]["tmdb_id"], "333")
        self.assertEqual(self.single_previews()[-1]["body"]["season"], 2)

    def test_single_late_preview_cannot_enable_or_replace_new_detail(self):
        self.page.evaluate("() => window.__testConfig.holdSinglePreviewIds=['10']")
        self.open_single_candidates()
        self.page.locator(".organize-candidate").first.click()
        self.page.wait_for_function("() => window.__pendingSinglePreviews.length === 1")

        self.page.keyboard.press("Escape")
        self.assertFalse(self.page.locator("#organizeReorganizeBtn").is_enabled())
        self.assertTrue(self.page.locator("#organizeNamingPreview").evaluate("el => el.hidden"))
        self.assertEqual(self.page.locator("#organizeNamingPreview").inner_html(), "")
        self.page.evaluate("() => window.__testConfig.holdSinglePreviewIds=[]")
        self.page.locator(".detail-btn").nth(1).click()
        self.page.wait_for_function("() => document.getElementById('organizeTmdbQuery').value === '旧识别标题'")
        self.page.evaluate("() => window.__releaseSinglePreview('10')")
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.locator("#organizeReorganizeBtn").is_enabled())
        self.assertTrue(self.page.locator("#organizeNamingPreview").evaluate("el => el.hidden"))
        self.assertEqual(self.page.locator("#organizeTmdbQuery").input_value(), "旧识别标题")

    def test_switching_detail_clears_previous_record_through_failed_response(self):
        for width in (390, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.evaluate("""() => {
                    const send=window.api;
                    window.api=(...args) => args[0]==='/api/logs/organize/11'
                        ? new Promise(resolve => window.failNewDetail=()=>resolve(
                            new Response(JSON.stringify({error:'日志不存在'}), {status:404})))
                        : send(...args);
                }""")
                self.page.locator('.detail-btn[data-id="10"]').click()
                title = self.page.locator("#organizeDetailTitle")
                title.filter(has_text="#10").wait_for()
                dialog = self.page.locator(".organize-detail-dialog")
                dialog.evaluate("async el => Promise.all(el.getAnimations().map(a => a.finished))")
                size = dialog.bounding_box()
                files = self.page.locator("#organizeDetailItems")
                self.assertIn("Series.S01E02.mkv", files.inner_text())
                self.page.keyboard.press("Escape")
                self.page.locator('.detail-btn[data-id="11"]').click()
                self.page.wait_for_function("typeof window.failNewDetail === 'function'")
                title.filter(has_text="#11").wait_for()
                self.assertEqual(files.text_content(), "")
                self.assertTrue(self.page.locator("#organizeReturnBtn").is_hidden())
                self.page.evaluate("() => { window.failNewDetail(); window.failNewDetail=null; }")
                self.page.locator("#organizeOperationState").filter(has_text="日志 #11：日志不存在").wait_for()
                self.assertEqual(files.text_content(), "")
                self.assertTrue(self.page.locator("#organizeRevertBtn").is_hidden())
                dialog.evaluate("async el => Promise.all(el.getAnimations().map(a => a.finished))")
                self.assertEqual(dialog.bounding_box(), size)
                self.page.keyboard.press("Escape")

    def test_stale_log_preview_can_open_other_successful_record_without_resubmission(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.evaluate("""() => Object.assign(window.__testConfig, {
          relatedLogsById:{'10':[{id:11,status:'success',updated_at:'2026-10-21 03:19:39'}]},
          singlePreviewFailures:['文件位置已变化，当前日志快照已过期；请查看同一文件的其它整理记录'],
        })""")
        self.open_single_candidates()
        self.page.locator('.organize-candidate').first.click()
        self.page.locator('#organizeOperationState').filter(has_text='快照已过期').wait_for()
        self.assertTrue(self.page.locator('#organizeReorganizeBtn').is_disabled())
        self.page.locator('#organizeSafetyNotice button').filter(has_text='#11 · 成功').click()
        self.page.locator('#organizeDetailTitle').filter(has_text='#11').wait_for()
        self.assertTrue(self.page.locator('#organizeSafetyNotice').is_hidden())
        self.assertFalse(any(call['path'].endswith('/reorganize') and call['method']=='POST' for call in self.calls()))
        self.assertTrue(self.page.locator('#organizeDetailModal').evaluate('el => el.scrollWidth <= el.clientWidth'))

    def test_desktop_detail_footer_pins_delete_left_and_labels_related_status(self):
        self.page.evaluate("""() => Object.assign(window.__testConfig, {
          relatedLogsById:{'10':[{id:11,status:'confirmed',updated_at:'2026-10-21 03:19:39'}]},
        })""")
        self.page.locator(".detail-btn").first.click()
        self.page.locator("#organizeDetailModal").wait_for(state="visible")
        self.page.locator('#organizeDetailTitle').filter(has_text='#10').wait_for()
        self.assertEqual(self.page.locator('#organizeSafetyNotice button').inner_text(), '#11 · 已确认')
        self.page.locator('.organize-detail-dialog').evaluate("""async node => {
            await Promise.all(node.getAnimations().map(animation => animation.finished));
        }""")
        # 状态文字曾以 flex:1 与按钮组平分底栏，把回收站挤到中间。
        footer, delete, primary = self.page.evaluate("""() => [
            '.organize-detail-footer', '#organizeDeleteBtn', '#organizeReorganizeBtn'
        ].map(selector => document.querySelector(selector).getBoundingClientRect().toJSON())""")
        assert footer and delete and primary
        self.assertLessEqual(delete['x'] - footer['x'], 25)
        self.assertLessEqual(footer['x'] + footer['width'] - primary['x'] - primary['width'], 25)
        self.assertEqual(len({round(box['y']) for box in (delete, primary)}), 1)

    def test_late_operation_transport_failure_does_not_overwrite_another_log(self):
        for action in ('returnOrganizeToSource', 'revertOrganize', 'deleteOrganizeGroup'):
            for phase in ('request', 'body'):
                with self.subTest(action=action, phase=phase):
                    self.page.evaluate('() => openOrganizeDetail(10)')
                    self.page.evaluate("""({action,phase}) => {
                      const originalApi=window.api;
                      window.__operationSettled=false;
                      window.api=(path,options={})=>{
                        if(path.startsWith('/api/logs/organize/10')&&options.method!=='GET'){
                          const failure=new Promise((_,reject)=>window.__failOperation=()=>reject(new Error('旧日志请求连接中断')));
                          return phase==='request'?failure:Promise.resolve({ok:true,json:()=>failure});
                        }
                        return originalApi(path,options);
                      };
                      window[action]().finally(()=>{
                        window.api=originalApi;window.__operationSettled=true;
                      });
                    }""", {'action':action,'phase':phase})
                    self.page.wait_for_function('() => typeof window.__failOperation === "function"')
                    self.page.evaluate('() => openOrganizeDetail(11)')
                    state = self.page.locator('#organizeOperationState').inner_text()
                    self.page.evaluate('() => {window.__failOperation();delete window.__failOperation;}')
                    self.page.wait_for_function('() => window.__operationSettled')
                    self.assertEqual(self.page.locator('#organizeOperationState').inner_text(), state)
                    self.assertIn('#11', self.page.locator('#organizeDetailTitle').inner_text())

    def test_current_operation_transport_failure_remains_visible(self):
        self.page.evaluate('() => openOrganizeDetail(10)')
        self.page.evaluate("""() => {
          const originalApi=window.api;
          window.api=(path,options={})=>options.method==='POST'
            ?Promise.reject(new Error('当前请求连接中断')):originalApi(path,options);
          return returnOrganizeToSource();
        }""")
        self.assertIn('当前请求连接中断', self.page.locator('#organizeOperationState').inner_text())

    def test_single_preview_success_respects_reorganize_permission(self):
        self.page.evaluate("() => window.__testConfig.detail11Reorganize=false")
        self.page.locator(".detail-btn").nth(1).click()
        self.page.locator("#organizeDetailModal").wait_for(state="visible")
        self.page.locator("#organizeTmdbQuery").fill("正确作品")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeNamingPreview:not([hidden])").wait_for()
        execute = self.page.locator("#organizeReorganizeBtn")
        self.assertTrue(execute.is_disabled())
        self.assertIn("不允许执行重新整理", self.page.locator("#organizeOperationState").inner_text())
        execute.click(force=True)
        self.assertFalse(any(call["path"].endswith("/reorganize") and call["method"] == "POST" for call in self.calls()))

    def test_single_confirm_discards_payload_when_preview_invalidates(self):
        self.prepare_single_preview()
        self.page.evaluate("""() => {
          window.__confirmGate = {promise: new Promise(resolve => { window.__confirmGateRelease = resolve; })};
          window.appConfirm = async options => {
            window.__confirmCalls.push(options);
            await window.__confirmGate.promise;
            return true;
          };
        }""")
        self.page.locator("#organizeReorganizeBtn").click()
        self.page.wait_for_function("() => window.__confirmCalls.length === 1")
        self.page.locator("#organizeTmdbQuery").fill("已变化未预览")
        self.assertFalse(self.page.locator("#organizeReorganizeBtn").is_enabled())
        self.page.evaluate("() => window.__confirmGateRelease()")
        self.page.wait_for_timeout(100)
        self.assertFalse(any(call["path"].endswith("/reorganize") and call["method"] == "POST" for call in self.calls()))
        self.assertEqual(self.single_previews()[0]["body"]["tmdb_id"], "111")

    def test_unknown_type_uses_release_parse_tv_and_submits_frozen_flat_preview(self):
        self.prepare_numeric_preview()
        self.assertEqual(self.page.locator("#organizeTmdbType").input_value(), "tv")
        self.assertTrue(self.page.locator("#organizeEpisodeOverrideField").evaluate("el => el.hidden"))
        self.assertEqual(self.page.locator("#organizeSeasonOverride").input_value(), "")
        self.assertIn("来源 · TMDB", self.page.locator("#organizeBatchSourceScope").inner_text())
        text_content = self.page.locator("#organizeBatchSourceScope").get_attribute("title")
        assert text_content is not None
        self.assertIn("每条日志仍由服务端", text_content)
        self.assertIn("Series/Correct/Season 1/Correct - S01E02.mkv", self.page.locator('[data-log-id="10"]').inner_text())
        self.assertIn("各自季集：S01E02", self.page.locator('[data-log-id="10"]').inner_text())
        preview = self.batch_previews()[0]["body"]
        self.assertEqual(preview["action"], "reorganize")
        self.assertEqual([entry["log_id"] for entry in preview["entries"]], [10, 11])
        self.assertEqual([entry["expected_version"] for entry in preview["entries"]], [4, 7])
        self.assertTrue(all(entry["operation_token"] for entry in preview["entries"]))
        self.assertEqual(preview["candidate"]["tmdb_id"], "8801")
        self.assertNotIn("episode", preview["candidate"])
        self.assertNotIn("season", preview["candidate"])
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/guangya/organize/status') && document.getElementById('organizeOperationState').textContent.includes('逐条结果已返回')")
        execute = self.execute_calls()[0]["body"]
        self.assertEqual(execute["entries"], preview["entries"])
        self.assertEqual(execute["candidate"], preview["candidate"])
        self.assertEqual(execute["preview_digest"], "digest-8801")
        self.assertIn("已完成", self.page.locator('[data-log-id="10"]').inner_text())
        self.assertNotIn("/reorganize/preview", [call["path"] for call in self.calls()])

    def test_mixed_source_titles_return_per_row_errors_and_disable_execute(self):
        self.page.evaluate("preview => window.__testConfig.previewById['111']=preview", _preview("111", errors=True))
        self.select_two_and_open()
        self.page.locator("#organizeTmdbQuery").fill("正确作品")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").first.click()
        self.page.locator("#organizeBatchPreview .organize-batch-preview-error").first.wait_for()
        self.assertEqual(self.page.locator("#organizeBatchPreview .organize-batch-preview-error").count(), 2)
        self.assertTrue(self.page.locator("#organizeBatchExecuteBtn").is_disabled())
        self.assertTrue(all("与日志 #" in text for text in self.page.locator(".organize-batch-preview-error").all_text_contents()))
        self.assertEqual(self.execute_calls(), [])
        preview = self.batch_previews()[0]["body"]
        self.assertEqual(preview["candidate"]["tmdb_id"], "111")
        self.assertNotIn("wrong-old-id", json.dumps(preview, ensure_ascii=False))

    def test_candidate_switch_ignores_late_response_and_executes_only_latest_digest(self):
        self.page.evaluate("() => window.__testConfig.holdPreviewIds=['111']")
        self.select_two_and_open()
        self.page.locator("#organizeTmdbQuery").fill("剧名")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").nth(0).click()
        self.page.wait_for_function("() => window.__pendingPreviews.length === 1")
        self.page.locator(".organize-candidate").nth(1).click()
        self.page.locator("#organizeBatchExecuteBtn:not([disabled])").wait_for()
        self.assertIn("候选 B", self.page.locator('.organize-candidate.selected').inner_text())
        self.assertIn("Series/Correct/Season 1/Correct - S01E02.mkv", self.page.locator('[data-log-id="10"]').inner_text())
        self.page.evaluate("() => window.__releasePreview('111')")
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.locator("#organizeBatchExecuteBtn").is_enabled())
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/guangya/organize/status')")
        execute = self.execute_calls()[0]["body"]
        self.assertEqual(execute["candidate"]["tmdb_id"], "222")
        self.assertEqual(execute["preview_digest"], "digest-222")
        self.assertEqual([call["body"]["candidate"]["tmdb_id"] for call in self.batch_previews()], ["111", "222"])

    def test_cancel_discards_late_preview_without_execute_or_download(self):
        self.page.evaluate("() => window.__testConfig.holdPreviewIds=['8801']")
        self.select_two_and_open()
        self.page.locator("#organizeTmdbQuery").fill("8801")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.wait_for_function("() => window.__pendingPreviews.length === 1")
        self.page.locator("#organizeBatchCancelBtn").click()
        self.page.locator("#organizeDetailModal").wait_for(state="hidden")
        self.page.evaluate("() => window.__releasePreview('8801')")
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.locator("#organizeBatchPreview").evaluate("el => el.hidden"))
        calls = self.calls()
        self.assertEqual(self.execute_calls(), [])
        self.assertFalse(any("download" in call["path"].lower() for call in calls))
        self.assertFalse(any(call["path"].endswith("/reorganize") or call["path"].endswith("/reorganize/preview") for call in calls))
        # 唯一 POST 是明确无副作用的整批预览，没有云盘写入/执行请求。
        self.assertEqual([call["path"] for call in calls if call["method"] == "POST"], ["/api/logs/organize/batch/preview"])

    def test_skipped_movie_unknown_and_nsfw_can_be_recycled_individually(self):
        self.use_real_confirmation()
        for index, media_type, provider in ((0, 'unknown', 'tmdb'), (1, 'movie', 'tmdb'), (1, 'movie', 'metatube')):
            with self.subTest(media_type=media_type, provider=provider):
                row = {**ROWS[index], 'status': 'skipped', 'media_type': media_type, 'provider': provider}
                self.enable_batch_delete_fixture(rows=[row])
                self.page.locator('.organize-row-select').check()
                self.assertTrue(self.page.locator('#organizeBatchDeleteBtn').is_enabled())
                self.assertTrue(self.page.locator('#organizeBatchRenameBtn').is_disabled())
                self.assertTrue(self.page.locator('#organizeBatchRevertBtn').is_disabled())
                before = len(self.execute_calls())
                state = self.confirm_batch_delete()
                self.assertIn('1 条成功；回收 2 个文件、1 个空目录', state.inner_text())
                self.assertIn('is-success', state.get_attribute('class') or '')
                self.assertEqual(len(self.execute_calls()), before + 1)
                payload = self.execute_calls()[-1]['body']
                self.assertEqual((payload['action'], payload['confirm']), ('delete', 'DELETE'))
                self.assertEqual([(item['log_id'], item['expected_version']) for item in payload['entries']], [(row['id'], row['version'])])
                self.assertTrue(payload['entries'][0]['operation_token'])
        self.assertEqual(len(self.page.evaluate('window.__confirmCalls')), 3)
        self.assertEqual(self.batch_previews(), [])

    def test_batch_delete_select_all_uses_only_current_page_cloud_rows_and_top_level_totals(self):
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.use_real_confirmation()
        self.enable_batch_delete_fixture(task_result={
            'success': True, 'action': 'delete', 'requested': 2, 'deleted': 6, 'empty_dirs_cleaned': 1,
            'completed': [{'log_id': row['id'], 'result': {'deleted': 2, 'empty_dirs_cleaned': 99}} for row in ROWS],
            'failed': [], 'warnings': [],
        })
        rows = self.page.evaluate('window.__testConfig.rows')
        local = {**ROWS[0], 'id': 99, 'record_key': 'local:99', 'origin': 'local', 'origin_label': '本地整理', 'actions': {'batch': False, 'detail': False}}
        other = {**rows[0], 'id': 12, 'record_key': 'guangya:12'}
        self.page.evaluate('pages => window.__testConfig.rowsByPage=pages', {'1': [*rows, local], '2': [other]})
        self.page.evaluate('() => loadOrganize(1)')
        self.page.locator('#organizeSelectAll').check()
        self.assertEqual(self.page.locator('.organize-row-select:checked').count(), 2)
        self.assertIn('已选 2 条', self.page.locator('#organizeBatchCount').inner_text())
        state = self.confirm_batch_delete()
        self.assertIn('2 条成功；回收 6 个文件、1 个空目录', state.inner_text())
        self.assertNotIn('99 个空目录', state.inner_text())
        self.assertEqual([entry['log_id'] for entry in self.execute_calls()[0]['body']['entries']], [10, 11])
        confirmation = self.page.evaluate('window.__confirmCalls[0]')
        self.assertEqual(confirmation['verifyText'], 'DELETE')
        for scope in ('直接父目录', '已确认归属', 'MF 目录', '其他文件', '公共下载目录', '来源根', '归档根'):
            self.assertIn(scope, confirmation['message'])
        self.assertEqual(len(self.page.evaluate('window.__confirmCalls')), 1)
        self.assertFalse(any(call['page'] == '2' for call in self.calls()))
        self.page.locator('#organizeNext').click()
        self.page.wait_for_function("() => document.getElementById('organizePageInfo').textContent.includes('第 2 / 2 页')")
        self.assertIn('已选 0 条', self.page.locator('#organizeBatchCount').inner_text())
        self.page.locator('#organizeSelectAll').check()
        self.assertEqual(self.page.locator('.organize-row-select:checked').count(), 1)
        self.assertEqual(self.page.locator('.organize-row-select').get_attribute('data-key'), 'guangya:12')
        self.assertIn('回收 6 个文件、1 个空目录', state.inner_text())

    def test_batch_delete_missing_totals_are_not_reported_as_zero_deleted(self):
        self.enable_batch_delete_fixture(task_result={
            'success': True, 'action': 'delete', 'requested': 2,
            'completed': [{'log_id': row['id'], 'result': {}} for row in ROWS],
            'failed': [], 'warnings': [],
        })
        state = self.run_batch_delete()
        self.assertIn('回收数量未返回，请核对日志', state.inner_text())
        self.assertNotIn('回收 0 个文件', state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')

    def test_batch_delete_cancel_confirmation_makes_no_write_and_preserves_selection(self):
        self.enable_batch_delete_fixture()
        self.use_real_confirmation()
        for select_all, cancel in ((False, 'button'), (True, 'escape')):
            with self.subTest(select_all=select_all, cancel=cancel):
                if select_all:
                    self.page.locator('#organizeSelectAll').check()
                else:
                    self.page.locator('.organize-row-select').first.check()
                self.page.locator('#organizeBatchDeleteBtn').click()
                self.page.locator('#appConfirmModal').wait_for(state='visible')
                self.assertEqual([call for call in self.calls() if call['method'] != 'GET'], [])
                self.page.locator('#appConfirmVerifyInput').fill('DELETE')
                if cancel == 'button':
                    self.page.locator('#appConfirmCancel').click()
                else:
                    self.page.keyboard.press('Escape')
                self.page.locator('#appConfirmModal').wait_for(state='hidden')
                self.assertTrue(self.page.locator('#organizeBatchDeleteBtn').is_enabled())
                self.assertEqual(self.page.locator('.organize-row-select:checked').count(), 2 if select_all else 1)
                self.assertEqual([call for call in self.calls() if call['method'] != 'GET'], [])

    def test_batch_delete_disables_duplicate_submission_through_confirmation_and_polling(self):
        self.enable_batch_delete_fixture()
        self.use_real_confirmation()
        self.page.evaluate("() => window.__testConfig.holdTaskIds=['batch-task']")
        self.page.locator('#organizeSelectAll').check()
        button = self.page.locator('#organizeBatchDeleteBtn')
        original_size = button.bounding_box()
        button.click()
        self.assertTrue(button.is_disabled())
        self.page.evaluate("() => runOrganizeBatch('delete')")
        self.assertEqual(len(self.page.evaluate('window.__confirmCalls')), 1)
        self.page.locator('#appConfirmVerifyInput').fill('DELETE')
        self.page.locator('#appConfirmSubmit').click()
        self.page.wait_for_function('() => window.__pendingTaskStatuses.length===1')
        self.assertTrue(button.is_disabled())
        busy_size = button.bounding_box()
        assert original_size is not None and busy_size is not None
        self.assertEqual((original_size['width'], original_size['height']), (busy_size['width'], busy_size['height']))
        self.page.evaluate("() => runOrganizeBatch('delete')")
        self.assertEqual(len(self.execute_calls()), 1)
        self.page.evaluate("() => window.__releaseTaskStatus('batch-task',{status:'completed',result:window.__testConfig.taskResult})")
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.includes('2 条成功')")
        self.assertEqual(len(self.execute_calls()), 1)

    def test_delete_relaxation_preserves_revert_and_correction_selection_rules(self):
        self.enable_batch_delete_fixture()
        self.page.locator('.organize-row-select').first.check()
        self.assertTrue(self.page.locator('#organizeBatchRenameBtn').is_disabled())
        self.assertTrue(self.page.locator('#organizeBatchRevertBtn').is_disabled())
        self.page.evaluate("() => runOrganizeBatch('revert')")
        self.page.locator('#organizeSelectAll').check()
        self.assertTrue(self.page.locator('#organizeBatchRenameBtn').is_enabled())
        self.page.locator('#organizeBatchRevertBtn').click()
        self.assertIn('仅支持剧集', self.page.locator('#organizeBatchState').inner_text())
        self.assertEqual(self.execute_calls(), [])
        self.assertEqual(self.page.evaluate('window.__confirmCalls'), [])
        self.enable_batch_delete_fixture(rows=[{**row, 'media_type': 'tv'} for row in ROWS])
        self.page.locator('#organizeSelectAll').check()
        self.page.locator('#organizeBatchRevertBtn').click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/logs/organize/batch' && call.method === 'POST')")
        self.assertEqual(self.execute_calls()[0]['body']['action'], 'revert')
        self.assertEqual(self.execute_calls()[0]['body']['confirm'], '')
        self.assertEqual(len(self.execute_calls()[0]['body']['entries']), 2)

    def test_batch_delete_warning_without_failures_is_visible_as_error(self):
        warning = 'STRM 精准收尾未完成：目标文件暂不可写'
        self.enable_batch_delete_fixture(task_result={
            'success': True, 'action': 'delete', 'requested': 2,
            'completed': [{'log_id': row['id'], 'result': {'deleted': 2}} for row in ROWS],
            'deleted': 4, 'empty_dirs_cleaned': 0, 'failed': [], 'warnings': [warning],
        })
        state = self.run_batch_delete()
        self.assertIn('批次完成，2 条成功；回收 4 个文件、0 个空目录', state.inner_text())
        self.assertIn(warning, state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')
        confirmation = self.page.evaluate('window.__confirmCalls.at(-1)')
        self.assertEqual(confirmation['title'], '批量移入光鸭回收站')
        self.assertEqual(confirmation['verifyText'], 'DELETE')
        request = self.execute_calls()[-1]['body']
        self.assertEqual(request['action'], 'delete')
        self.assertEqual(request['confirm'], 'DELETE')
        self.assertEqual([item['log_id'] for item in request['entries']], [10, 11])

    def test_batch_delete_failure_and_warning_are_both_visible(self):
        warning = 'STRM 精准收尾未完成：目标文件暂不可写'
        error = '日志状态或版本已变化，请刷新后重试'
        self.enable_batch_delete_fixture(task_status='partial', task_result={
            'success': False, 'action': 'delete', 'requested': 2,
            'completed': [{'log_id': 10, 'result': {'deleted': 2, 'empty_dirs_cleaned': 99}}],
            'failed': [{'log_id': 11, 'error': error}],
            # 包含失败日志中已回收的一个文件，不能仅汇总 completed。
            'deleted': 3, 'empty_dirs_cleaned': 1, 'warnings': [warning],
        })
        state = self.run_batch_delete()
        text = state.inner_text()
        self.assertIn('1 条失败', text)
        self.assertIn('1 条成功', text)
        self.assertIn('#11', text)
        self.assertIn('回收 3 个文件、1 个空目录', text)
        self.assertIn(error, text)
        self.assertIn(warning, text)
        self.assertIn('is-error', state.get_attribute('class') or '')
        request = self.execute_calls()[-1]['body']
        self.assertEqual(request['action'], 'delete')
        self.assertEqual(request['confirm'], 'DELETE')

        self.page.evaluate("() => Object.assign(window.__testConfig,{rows:[],holdTimeline:true})")
        before = self.page.locator('#organizeList').inner_html()
        self.page.locator('#refreshLogsBtn').click()
        self.page.wait_for_function('() => window.__pendingTimelines.length===1')
        self.assertEqual(self.page.locator('#organizeList').inner_html(), before)
        self.assertEqual(state.inner_text(), text)
        self.page.evaluate('() => window.__pendingTimelines.shift()()')
        self.page.locator('#organizeList').filter(has_text='暂无整理日志').wait_for()
        self.assertEqual(state.inner_text(), text)
        self.assertIn('is-error', state.get_attribute('class') or '')
        self.assertEqual(len(self.execute_calls()), 1)

    def test_batch_delete_all_failed_retains_each_error_and_actual_partial_file_count(self):
        self.enable_batch_delete_fixture(task_status='failed', task_result={
            'success': False, 'action': 'delete', 'requested': 2,
            'completed': [], 'failed': [{'log_id': 10, 'error': '视频暂不可写'}, {'log_id': 11, 'error': '字幕回收失败'}],
            'deleted': 1, 'empty_dirs_cleaned': 0, 'warnings': ['直接父目录仍有其他内容，已保留'],
        })
        text = self.run_batch_delete().inner_text()
        for expected in ('0 条成功', '2 条失败', '#10 视频暂不可写', '#11 字幕回收失败', '回收 1 个文件、0 个空目录', '直接父目录仍有其他内容，已保留'):
            self.assertIn(expected, text)

    def test_batch_delete_missing_or_duplicate_receipts_do_not_imply_success(self):
        self.enable_batch_delete_fixture(task_result={
            'success': True, 'action': 'delete', 'requested': 2,
            'completed': [{'log_id': 10, 'result': {'deleted': 2}}, {'log_id': 10, 'result': {'deleted': 2}}],
            'deleted': 2, 'empty_dirs_cleaned': 0, 'failed': [], 'warnings': [],
        })
        state = self.run_batch_delete()
        self.assertIn('1 条成功', state.inner_text())
        self.assertIn('1 条缺少执行结果，请刷新日志核实', state.inner_text())
        self.assertNotIn('2 条成功', state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')

    def test_batch_delete_submission_failure_stays_visible_after_refresh(self):
        self.enable_batch_delete_fixture()
        self.page.evaluate("""() => {
            const oldApi=window.api;
            window.api=(url,options={})=>url==='/api/logs/organize/batch'
                ? Promise.reject(new Error('回收请求网络中断，请核实后重试')) : oldApi(url,options);
        }""")
        self.page.locator('#organizeSelectAll').check()
        self.page.locator('#organizeBatchDeleteBtn').click()
        state = self.page.locator('#organizeBatchState')
        state.filter(has_text='回收请求网络中断').wait_for()
        self.assertTrue(self.page.locator('#organizeBatchDeleteBtn').is_enabled())
        self.page.evaluate('() => refreshActive()')
        self.assertIn('回收请求网络中断，请核实后重试', state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')

    def test_batch_delete_stopped_task_retains_receipts_counts_and_warning(self):
        self.enable_batch_delete_fixture(task_status='stopped', task_result={
            'success': False, 'action': 'delete', 'requested': 2,
            'completed': [{'log_id': 10, 'result': {'deleted': 2}}], 'failed': [],
            'deleted': 3, 'empty_dirs_cleaned': 0, 'warnings': ['父目录清理尚未完成'],
        })
        state = self.run_batch_delete()
        for expected in ('1 条成功', '回收 3 个文件、0 个空目录', '1 条缺少执行结果', '后台操作已停止', '父目录清理尚未完成'):
            self.assertIn(expected, state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')

    def test_single_detail_delete_displays_actual_counts_and_directory_warning(self):
        self.enable_batch_delete_fixture()
        self.use_real_confirmation()
        self.page.evaluate("""() => window.__testConfig.singleTaskResult={
            success:true,deleted:3,empty_dirs_cleaned:1,warnings:['另一个直接父目录暂不可清理']
        }""")
        self.page.locator('.detail-btn').first.click()
        self.page.locator('#organizeDeleteBtn').click()
        self.page.locator('#appConfirmVerifyInput').fill('DELETE')
        self.page.locator('#appConfirmSubmit').click()
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.includes('回收 3 个文件、1 个空目录')")
        state = self.page.locator('#organizeOperationState')
        self.assertIn('另一个直接父目录暂不可清理', state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')
        deletes = [call for call in self.calls() if call['method'] == 'DELETE']
        self.assertEqual([(call['path'], call['body']['confirm']) for call in deletes], [('/api/logs/organize/10', 'DELETE')])
        self.assertEqual(self.execute_calls(), [])

    def test_partial_task_result_uses_completed_and_failed_contract(self):
        self.page.evaluate("() => window.__testConfig.taskResult={success:false,action:'reorganize',requested:2,completed:[{log_id:10,result:{file_name:'done.mkv'}}],failed:[{log_id:11,error:'目标已存在'}],warnings:[]}")
        self.prepare_numeric_preview()
        self.page.evaluate("() => window.__testConfig.taskStatus='partial'")
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.includes('有 1 条失败')")
        self.assertIn("已完成", self.page.locator('[data-log-id="10"]').inner_text())
        failed = self.page.locator('[data-log-id="11"]').inner_text()
        self.assertIn("执行失败", failed)
        self.assertIn("目标已存在", failed)
        self.assertTrue(self.page.locator("#organizeBatchExecuteBtn").is_disabled())
        self.assertEqual(self.execute_calls()[0]["body"]["preview_digest"], "digest-8801")
        status_calls = [call for call in self.calls() if call["path"] == "/api/guangya/organize/status"]
        self.assertEqual([call["taskId"] for call in status_calls], ["batch-task"])

    def test_all_failed_batch_keeps_each_row_error(self):
        self.page.evaluate("""() => {
          window.__testConfig.taskStatus='failed';
          window.__testConfig.taskResult={success:false,action:'reorganize',requested:2,completed:[],failed:[
            {log_id:10,error:'第十条冲突'}, {log_id:11,error:'第十一条权限不足'}
          ],warnings:[]};
        }""")
        self.prepare_numeric_preview()
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.includes('有 2 条失败')")
        self.assertIn("第十条冲突", self.page.locator('[data-log-id="10"]').inner_text())
        self.assertIn("第十一条权限不足", self.page.locator('[data-log-id="11"]').inner_text())
        status_calls = [call for call in self.calls() if call["path"] == "/api/guangya/organize/status"]
        self.assertEqual([call["taskId"] for call in status_calls], ["batch-task"])

    def test_single_completed_task_with_failed_receipt_is_not_success(self):
        self.page.evaluate("() => window.__testConfig.singleTaskResult={success:false,error:'单条写入失败'}")
        self.prepare_single_preview()
        self.page.locator("#organizeReorganizeBtn").click()
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.includes('单条写入失败')")
        text_content = self.page.locator("#organizeOperationState").get_attribute("class")
        assert text_content is not None
        self.assertIn("is-error", text_content)
        self.assertNotIn("云端操作已完成", self.page.locator("#organizeOperationState").inner_text())
        status_calls = [call for call in self.calls() if call["path"] == "/api/guangya/organize/status"]
        self.assertEqual([call["taskId"] for call in status_calls], ["single-task"])
        self.assertTrue(self.page.locator("#organizeReorganizeBtn").is_disabled())
        self.page.evaluate("() => runOrganizeReorganize()")
        submitted = [call for call in self.calls() if call["path"].endswith("/reorganize") and call["method"] == "POST"]
        self.assertEqual(len(submitted), 1)

    def test_stopped_cancelled_and_manual_review_are_terminal_errors(self):
        self.prepare_single_preview()
        cases = [
            ("stopped", "后台操作已停止"),
            ("cancelled", "后台操作已取消"),
            ("manual_review", "后台操作需要人工复核"),
        ]
        for status, expected in cases:
            self.page.locator(".organize-candidate").first.click()
            self.page.locator("#organizeReorganizeBtn:not([disabled])").wait_for()
            self.page.evaluate("([status,message]) => { window.__testConfig.singleTaskStatus=status; window.__testConfig.singleTaskMessage=message; }", [status, expected])
            before = len([call for call in self.calls() if call["path"] == "/api/guangya/organize/status" and call["taskId"] == "single-task"])
            self.page.locator("#organizeReorganizeBtn").click()
            self.page.wait_for_function("before => window.__apiCalls.filter(call => call.path === '/api/guangya/organize/status' && call.taskId === 'single-task').length > before", arg=before)
            self.page.wait_for_function("expected => document.getElementById('organizeOperationState').textContent.includes(expected)", arg=expected)
            count = len([call for call in self.calls() if call["path"] == "/api/guangya/organize/status" and call["taskId"] == "single-task"])
            self.page.wait_for_timeout(1100)
            self.assertEqual(len([call for call in self.calls() if call["path"] == "/api/guangya/organize/status" and call["taskId"] == "single-task"]), count)
            text_content = self.page.locator("#organizeOperationState").get_attribute("class")
            assert text_content is not None
            self.assertIn("is-error", text_content)
            self.assertTrue(self.page.locator("#organizeReorganizeBtn").is_disabled())

    def test_late_batch_task_error_does_not_touch_new_detail(self):
        self.page.evaluate("() => window.__testConfig.holdTaskIds=['batch-task']")
        self.prepare_numeric_preview()
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => window.__pendingTaskStatuses.length===1")
        self.page.keyboard.press("Escape")
        self.page.locator(".detail-btn").nth(1).click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/logs/organize/11')")
        self.page.wait_for_function("() => document.getElementById('organizeTmdbQuery').value==='旧识别标题'")
        self.assertEqual(self.page.locator("#organizeOperationState").inner_text(), "")
        self.page.evaluate("() => window.__releaseTaskStatus('batch-task',{status:'failed',error:'旧弹窗任务失败',result:{success:false,failed:[{log_id:10,error:'旧弹窗任务失败'}]}})")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.locator("#organizeOperationState").inner_text(), "")
        text_content = self.page.locator("#organizeOperationState").get_attribute("class")
        assert text_content is not None
        self.assertNotIn("is-error", text_content)

    def test_nsfw_source_is_visible_and_numeric_search_does_not_become_tmdb_id(self):
        self.page.evaluate("() => window.__testConfig.nsfw=true")
        self.select_two_and_open()
        self.assertFalse(self.page.locator("#organizeSafetyNotice").evaluate("el => el.hidden"))
        self.assertIn("NSFW", self.page.locator("#organizeSafetyNotice").inner_text())
        self.assertEqual(self.page.locator("#organizeBatchSourceScope").inner_text(), "NSFW · MetaTube")
        self.page.locator("#organizeTmdbQuery").fill("12345")
        self.page.locator("#organizeTmdbSearchBtn").click()
        self.page.locator(".organize-candidate").click()
        preview = self.batch_previews()[0]["body"]
        self.assertEqual(preview["candidate"]["provider"], "metatube")
        self.assertEqual(preview["candidate"]["external_id"], "ABC-123")
        self.assertNotIn("tmdb_id", preview["candidate"])
        search = next(call for call in self.calls() if call["path"].endswith("/recognition/search"))
        self.assertEqual(search["body"]["query"], "12345")

    def test_explicit_id_is_not_zero_confidence_and_post_action_warnings_remain_visible(self):
        self.prepare_numeric_preview()
        self.assertIn("指定 ID", self.page.locator('.organize-candidate.selected').inner_text())
        self.assertNotIn("0%", self.page.locator('.organize-candidate.selected').inner_text())
        self.page.evaluate("() => window.__testConfig.taskResult.warnings=['STRM 同步暂未启动']")
        self.page.locator("#organizeBatchExecuteBtn").click()
        self.page.wait_for_function("() => document.querySelector('#organizeOperationState').textContent.includes('联动警告')")
        self.assertIn("STRM 同步暂未启动", self.page.locator('#organizeBatchPreview').inner_text())
        self.assertEqual(self.page.locator('.organize-batch-preview-result.is-success').count(), 2)
        self.assertEqual(self.page.locator('#organizeBatchCancelBtn').inner_text(), '关闭')

    def test_late_single_detail_cannot_replace_a_new_batch_dialog(self):
        self.page.evaluate("() => window.__testConfig.holdDetailIds=['10']")
        self.page.locator('.detail-btn').first.click()
        self.page.wait_for_function("() => window.__pendingDetails.length===1")
        self.page.keyboard.press('Escape')
        self.page.evaluate("() => window.__testConfig.holdDetailIds=[]")
        self.select_two_and_open()
        self.page.evaluate("() => window.__pendingDetails.shift()()")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.locator('#organizeDetailTitle').inner_text(), '批量纠正识别')
        self.assertFalse(self.page.locator('#organizeBatchActions').evaluate('e=>e.hidden'))
        self.assertTrue(self.page.locator('#organizeEpisodeOverrideField').evaluate('e=>e.hidden'))
        self.assertEqual(self.execute_calls(), [])

    def test_single_correction_keeps_single_preview_and_action_routes(self):
        self.prepare_single_preview()
        single_preview = [call for call in self.calls() if call["path"].endswith("/reorganize/preview")]
        self.assertEqual(len(single_preview), 1)
        self.page.locator("#organizeReorganizeBtn").click()
        self.page.wait_for_function("() => window.__apiCalls.some(call => call.path === '/api/logs/organize/10/reorganize' && call.method === 'POST')")
        action = next(call for call in self.calls() if call["path"] == "/api/logs/organize/10/reorganize")
        self.assertIn("expected_version", action["body"])
        self.assertEqual(action["body"]["preview_digest"], "single-digest-111")
        self.assertFalse(self.batch_previews())

    def skip_calls(self):
        return [call for call in self.page.evaluate('window.__apiCalls') if call['path'] == '/api/logs/organize/batch/skip']

    def test_batch_skip_targets_only_selected_pending_logs_after_confirmation(self):
        skip = self.page.locator('#organizeBatchSkipBtn')
        self.page.locator('.organize-row-select').nth(1).check()
        self.assertTrue(skip.is_disabled())  # 只选了失败日志，没有可跳过的待确认
        self.page.locator('.organize-row-select').nth(0).check()
        self.assertTrue(skip.is_enabled())
        self.page.evaluate('window.__confirmAnswer=false')
        skip.click()
        self.page.wait_for_function("() => window.__confirmCalls.length === 1")
        self.assertEqual(self.skip_calls(), [])
        self.assertIn('文件保持原位', self.page.evaluate('window.__confirmCalls[0].message'))
        self.page.evaluate('window.__confirmAnswer=true')
        timelines = len([call for call in self.page.evaluate('window.__apiCalls') if call['path'] == '/api/logs/organize/timeline'])
        skip.click()
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.startsWith('已跳过')")
        self.assertEqual([call['body'] for call in self.skip_calls()], [{'log_ids': [10]}])
        state = self.page.locator('#organizeBatchState')
        self.assertIn('已跳过 1 条待确认日志，文件保持原位', state.inner_text())
        self.assertIn('is-success', state.get_attribute('class') or '')
        self.page.wait_for_function(f"() => window.__apiCalls.filter(call => call.path === '/api/logs/organize/timeline').length > {timelines}")

    def test_batch_skip_reports_logs_without_a_pending_group(self):
        self.page.evaluate("() => { window.__testConfig.skipFailIds=[10]; }")
        self.page.locator('.organize-row-select').nth(0).check()
        self.page.locator('#organizeBatchSkipBtn').click()
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.startsWith('已跳过')")
        state = self.page.locator('#organizeBatchState')
        self.assertIn('1 条未跳过：该日志没有可跳过的待确认组', state.inner_text())
        self.assertIn('is-error', state.get_attribute('class') or '')

    def test_detail_offers_skip_only_when_the_log_has_a_pending_group(self):
        self.page.evaluate("() => openOrganizeDetail(11)")
        self.page.locator('#organizeDetailModal').wait_for(state='visible')
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent === ''")
        self.assertTrue(self.page.locator('#organizeSkipBtn').is_hidden())
        self.page.evaluate("() => { window.__testConfig.detailSkip=true; return openOrganizeDetail(10); }")
        skip = self.page.locator('#organizeSkipBtn')
        skip.wait_for(state='visible')
        details = len([call for call in self.page.evaluate('window.__apiCalls') if call['path'] == '/api/logs/organize/10'])
        skip.click()
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.startsWith('已跳过')")
        self.assertEqual([call['body'] for call in self.skip_calls()], [{'log_ids': [10]}])
        self.assertIn('跳过此组', self.page.evaluate('window.__confirmCalls.at(-1).confirmText'))
        self.assertGreater(len([call for call in self.page.evaluate('window.__apiCalls') if call['path'] == '/api/logs/organize/10']), details)

    def test_batch_skip_keeps_only_failed_logs_selected_after_refresh(self):
        self.page.evaluate("""async () => {
            window.__testConfig.rows.forEach(row=>row.status='manual');
            window.__testConfig.skipFailIds=[11];
            await loadOrganize(1);
        }""")
        self.page.locator('#organizeSelectAll').check()
        self.page.locator('#organizeBatchSkipBtn').click()
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.includes('1 条未跳过') && !document.getElementById('organizeBatchSkipBtn').disabled")
        self.assertFalse(self.page.locator('.organize-row-select').nth(0).is_checked())
        self.assertTrue(self.page.locator('.organize-row-select').nth(1).is_checked())
        self.assertIn('当前页已选 1 条', self.page.locator('#organizeBatchCount').inner_text())
        self.assertIn('跳过', self.page.locator('#organizeList tr').nth(0).inner_text())
        self.assertIn('待确认', self.page.locator('#organizeList tr').nth(1).inner_text())

    def test_detail_skip_blocks_duplicate_requests_and_cancel_restores_button(self):
        self.page.evaluate("""async () => {
            window.__testConfig.detailSkip=true;
            window.appConfirm=options=>{window.__confirmCalls.push(options);return new Promise(resolve=>window.__finishSkipConfirmation=resolve);};
            await openOrganizeDetail(10);
        }""")
        skip = self.page.locator('#organizeSkipBtn')
        self.page.wait_for_function("() => document.getElementById('organizeDetailModal').getAnimations({subtree:true}).every(animation=>animation.playState==='finished')")
        size = skip.bounding_box()
        skip.click()
        self.assertTrue(skip.is_disabled())
        self.assertEqual(skip.bounding_box(), size)
        self.page.evaluate('skipOrganizeGroup()')
        self.assertEqual(len(self.page.evaluate('window.__confirmCalls')), 1)
        self.page.evaluate('window.__finishSkipConfirmation(false)')
        self.page.wait_for_function("() => !document.getElementById('organizeSkipBtn').disabled")
        self.assertEqual(self.skip_calls(), [])
        skip.click()
        self.page.evaluate('window.__finishSkipConfirmation(true)')
        self.page.wait_for_function("() => document.getElementById('organizeOperationState').textContent.startsWith('已跳过')")
        self.assertEqual(len(self.skip_calls()), 1)
        self.assertTrue(skip.is_hidden())

    def test_mobile_skip_footer_and_toolbar_use_full_width_without_overflow(self):
        self.page.set_viewport_size({'width': 320, 'height': 740})
        self.page.evaluate("window.__testConfig.detailSkip=true")
        toolbar = self.page.locator('.logs-batch-actions').bounding_box()
        skip_batch = self.page.locator('#organizeBatchSkipBtn').bounding_box()
        self.assertIsNotNone(toolbar)
        self.assertIsNotNone(skip_batch)
        self.assertAlmostEqual(toolbar['width'], skip_batch['width'], delta=1)
        self.page.locator('.detail-btn').first.click()
        self.page.locator('#organizeSkipBtn').wait_for(state='visible')
        self.page.wait_for_function("() => document.getElementById('organizeDetailModal').getAnimations({subtree:true}).every(animation=>animation.playState==='finished')")
        footer = self.page.locator('.organize-single-actions').bounding_box()
        self.assertIsNotNone(footer)
        for selector in ('#organizeSkipBtn', '#organizeDeleteBtn', '#organizeReorganizeBtn'):
            box = self.page.locator(selector).bounding_box()
            self.assertIsNotNone(box)
            self.assertAlmostEqual(box['width'], footer['width'], delta=1)
            self.assertGreaterEqual(box['height'], 42)
        self.assertTrue(self.page.locator('#organizeDetailModal').evaluate('node=>node.scrollWidth<=node.clientWidth'))

    def test_batch_skip_uses_real_confirmation_and_keeps_file_actions_idle(self):
        self.use_real_confirmation()
        self.page.locator('.organize-row-select').first.check()
        self.page.locator('#organizeBatchSkipBtn').click()
        self.page.locator('#appConfirmModal').wait_for(state='visible')
        self.assertIn('文件保持原位', self.page.locator('#appConfirmMessage').inner_text())
        self.assertEqual(self.skip_calls(), [])
        self.page.locator('#appConfirmSubmit').click()
        self.page.wait_for_function("() => document.getElementById('organizeBatchState').textContent.startsWith('已跳过')")
        self.assertEqual(len(self.skip_calls()), 1)
        self.assertFalse(any(call['method']=='DELETE' or call['path']=='/api/logs/organize/batch' for call in self.calls()))


if __name__ == "__main__":
    unittest.main()
