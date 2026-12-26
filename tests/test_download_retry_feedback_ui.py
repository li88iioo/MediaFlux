"""执行真实页面函数，验证无操作回执不冒报成功且跳过原因可见。"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), '需要 Node.js 执行页面函数')
class DownloadRetryFeedbackUITests(unittest.TestCase):
    @staticmethod
    def batch_retry_source():
        script = Path('app/static/js/downloads.js').read_text()
        reader = script[script.index('const resubmitReviewInstruction'):script.index('async function resubmitIssue(')]
        batch = script[script.index('async function resubmitIssuesBatch'):script.index('async function clearIssuesBatch')]
        return reader + batch

    def run_js(self, source):
        result = subprocess.run(['node', '--input-type=module'], input=source, text=True,
                                capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_rss_mark_zero_is_warning_and_positive_count_is_success(self):
        template = Path('app/templates/rss.html').read_text()
        function = 'async function batchMark' + template.split('async function batchMark', 1)[1].split('async function dlEntry', 1)[0]
        result = self.run_js('''
let updated=0;
const alerts=[];
const batchRequest=async()=>({updated});
const appAlert=async value=>alerts.push(value);
const loadEntries=()=>{};
''' + function + '''
await batchMark(false);
updated=1;
await batchMark(false);
console.log(JSON.stringify(alerts));
''')
        self.assertEqual(result[0]['type'], 'warning')
        self.assertIn('状态未改变', result[0]['message'])
        self.assertEqual(result[1]['type'], 'success')
        self.assertIn('已更新 1', result[1]['message'])

    def run_batch_retry(self, target, ids, status, receipt):
        fixture = json.dumps({'target': target, 'ids': ids, 'status': status, 'receipt': receipt})
        result = self.run_js('''
const {target,ids,status,receipt}=''' + fixture + ''';
const selectedIssueIds=new Set(ids);
let issueBatchBusy=false;
const issueActionBusy=new Set();
let issueTargetRevisions={qb:'qb-original',guangya:'guangya-original'};
const alerts=[];
const calls=[];
const appConfirm=async()=>{
    // 确认框打开期间刷新了列表，提交仍应核验原先看到的目标。
    issueTargetRevisions={qb:'qb-new',guangya:'guangya-new'};
    return true;
};
const appAlert=value=>alerts.push(value);
const syncIssueSelectionControls=()=>{};
const syncVisibleIssueActions=()=>{};
const loadOverview=async()=>{};
const api=async(path,options)=>{
    calls.push({path,method:options.method,body:JSON.parse(options.body)});
    if(receipt.transport_error)throw new Error('connection lost');
    return {status,ok:status>=200&&status<300,json:async()=>receipt};
};
''' + self.batch_retry_source() + '''
const accepted=await resubmitIssuesBatch(target);
console.log(JSON.stringify({alerts,accepted,selected:[...selectedIssueIds],calls,posts:calls.length,busy:issueBatchBusy}));
''')
        self.assertEqual(result['calls'], [{
            'path': '/api/downloads/issues/batch/resubmit',
            'method': 'POST',
            'body': {'request_ids': ids, 'target': target, 'expected_target_revision': f'{target}-original'},
        }])
        return result

    def test_skipped_retry_displays_backend_reason_without_changing_counts(self):
        result = self.run_batch_retry('guangya', [334], 200, {
            'ok': False, 'succeeded': 0, 'partial': 0, 'failed': 0, 'skipped': 1,
            'items': [{'source_request_id': 334, 'outcome': 'skipped', 'error': '光鸭任务仍在处理'}],
        })
        self.assertEqual(result['alerts'][0]['type'], 'warning')
        self.assertIn('跳过 1 条', result['alerts'][0]['message'])
        self.assertIn('请求 #334：光鸭任务仍在处理', result['alerts'][0]['message'])
        self.assertFalse(result['accepted'])
        self.assertEqual(result['selected'], [334])

    def test_batch_retry_deselects_accepted_and_unconfirmed_items(self):
        cases = (
            (403, {'error': '凭据已过期'}, [334, 335, 336, 337], False, 'error'),
            (200, {'ok': False, 'failed': 4, 'items': [
                {'source_request_id': id, 'outcome': 'failed', 'error': '明确拒绝'} for id in range(334, 338)
            ]}, [334, 335, 336, 337], False, 'error'),
            (200, {'ok': False, 'succeeded': 1, 'partial': 1, 'failed': 1, 'skipped': 1, 'items': [
                {'source_request_id': 334, 'outcome': 'succeeded'},
                {'source_request_id': 335, 'outcome': 'partial', 'error': '另一端失败'},
                {'source_request_id': 336, 'outcome': 'failed', 'error': '明确拒绝'},
                {'source_request_id': 337, 'outcome': 'skipped', 'duplicate': True, 'error': '已在处理'},
            ]}, [336, 337], True, 'warning'),
            (200, {'ok': True, 'succeeded': 4, 'items': [
                {'source_request_id': id, 'outcome': 'succeeded'} for id in range(334, 338)
            ]}, [], True, 'success'),
            (200, {}, [], False, 'warning'),
            (200, {'ok': False, 'failed': 1, 'items': [
                {'source_request_id': 334, 'outcome': 'failed', 'error': '明确拒绝'},
            ]}, [], False, 'warning'),
            (502, {'error': '网关无法读取响应'}, [], False, 'warning'),
            (0, {'transport_error': True}, [], False, 'warning'),
        )
        for status, receipt, selected, accepted, tone in cases:
            with self.subTest(receipt=receipt):
                result = self.run_batch_retry('qb', [334, 335, 336, 337], status, receipt)
                self.assertEqual(result['selected'], selected)
                self.assertEqual(result['accepted'], accepted)
                self.assertEqual(result['alerts'][0]['type'], tone)
                self.assertEqual(result['posts'], 1)
                self.assertFalse(result['busy'])
                if receipt.get('error') and tone == 'error':
                    self.assertIn(receipt['error'], result['alerts'][0]['message'])
                if not selected and not accepted:
                    self.assertIn('待核对', result['alerts'][0]['title'])
                    self.assertIn('刷新待处理列表', result['alerts'][0]['message'])
                    self.assertIn('勿直接重复提交', result['alerts'][0]['message'])
