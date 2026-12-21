from __future__ import annotations

import json
import re
import shutil
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser dependency
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "app/templates/discovery.html"
PROFILE_DIALOG = ROOT / "app/templates/_media_profile_dialog.html"
SCRIPT = ROOT / "app/static/js/discovery.js"
STYLES = ROOT / "app/static/css/main.css"


class DiscoverySearchUIContractTests(unittest.TestCase):
    def setUp(self):
        self.template = (
            TEMPLATE.read_text(encoding="utf-8")
            + PROFILE_DIALOG.read_text(encoding="utf-8")
        )
        self.script = SCRIPT.read_text(encoding="utf-8")
        self.styles = STYLES.read_text(encoding="utf-8")

    def test_template_has_stable_search_form_and_pagination_sentinel(self):
        for contract in (
            'id="discovery-search-form"',
            'id="discovery-search-query"',
            'type="search"',
            'id="discovery-search-submit"',
            'id="discovery-page-sentinel"',
            'id="discovery-load-more-row"',
            'id="discovery-load-more"',
        ):
            self.assertIn(contract, self.template)
        self.assertRegex(
            self.template,
            re.compile(
                r'<form[^>]+class="[^"]*discovery-search-form[^"]*"[^>]*>.*?'
                r'<button[^>]+type="submit"',
                re.S,
            ),
        )

    def test_toolbar_contains_compact_search_and_icon_only_actions(self):
        toolbar = re.search(r'<div class="discovery-toolbar">(?P<body>.*?)</div>\s*</section>', self.template, re.S)
        assert (toolbar) is not None
        body = toolbar.group("body")
        self.assertRegex(body, re.compile(r'<form[^>]+id="discovery-search-form".*?<div[^>]+id="discovery-filter-region"', re.S))
        self.assertRegex(
            body,
            re.compile(
                r'<div class="discovery-search-field">.*?'
                r'<input[^>]+id="discovery-search-query".*?'
                r'<button[^>]+id="discovery-search-submit"[^>]+aria-label="搜索"',
                re.S,
            ),
        )
        for removed in ("SEARCH / MEDIA", "SHELF / 01", "放映排期按来源自动编排", ">检索<", ">刷新<"):
            self.assertNotIn(removed, self.template)
        self.assertNotIn('id="discovery-sequence"', self.template)
        self.assertIn('aria-label="等待数据源"', self.template)
        self.assertNotIn("sequence: document.getElementById", self.script)
        self.assertNotIn("elements.sequence", self.script)
        self.assertIn("elements.providerStatus.setAttribute('aria-label', summary)", self.script)
        self.assertIn("elements.providerStatus.title = summary", self.script)
        self.assertIn("elements.providerStatus.replaceChildren(icon", self.script)

    def test_filter_controls_render_as_active_compact_modules(self):
        for contract in (
            "discovery-filter-label",
            "label.classList.toggle('is-active', Boolean(select.value))",
            "elements.filters.hidden = !usable.length",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-filter-control\s*\{[^}]*height:\s*40px[^}]*border:\s*1px solid", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-filter-control \.form-select\s*\{[^}]*border:\s*0[^}]*background:\s*transparent", re.S),
        )
        self.assertIn(".discovery-filter-control.is-active", self.styles)
        # 点击聚焦不再给筛选模块加绿色描边或内阴影。
        self.assertNotIn(".discovery-page .discovery-filter-control:focus-within", self.styles)
        self.assertIn(".discovery-page .discovery-filter-control .form-select:focus-visible", self.styles)
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-toolbar-meta\s*\{[^}]*grid-column:\s*3", re.S),
        )

    def test_search_mode_uses_existing_grid_and_discovery_search_contract(self):
        for contract in (
            "searchQuery:",
            "searchProviders:",
            "state.mode === 'search'",
            "elements.searchForm.addEventListener('submit'",
            "'/api/discovery/search'",
            "searchRetry?.providers ?? state.searchProviders",
            "providers: providers.join(',')",
            "loadActive({preserveContent: true}",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"state\.mode\s*=\s*'search'.*?elements\.grid\.hidden\s*=\s*false", re.S),
        )

    def test_card_meta_deduplicates_year_already_present_in_release_date(self):
        self.assertIn("const year = String(item.year || '').trim();", self.script)
        self.assertIn("const releaseDate = String(item.release_date || '').trim();", self.script)
        self.assertIn(
            "const releaseYear = releaseDate.match(/^(\\d{4})(?:[-/.年]|$)/)?.[1] || '';",
            self.script,
        )
        self.assertIn("if (year && year !== releaseYear) parts.push(year);", self.script)
        self.assertNotIn("if (item.year) parts.push(String(item.year));", self.script)

    def test_media_detail_deep_link_reuses_dialog_and_cleans_url_on_close(self):
        for contract in (
            "function detailIdentityFromLocation()",
            "params.get('detail_provider')",
            "params.get('detail_type')",
            "params.get('detail_id')",
            "function detailReturnLocation()",
            "get('return_query')",
            "get('return_to')",
            "search.set('q', query)",
            "return `/search?${search.toString()}`;",
            "return ['/rss#media', '/rss#watchlist', '/rss#calendar'].includes(returnTo) ? returnTo : '';",
            "function clearDetailLocation()",
            "function leaveDetailLocation()",
            "function syncDetailCloseCopy()",
            "returnTo === '/rss#media'",
            "label = '返回媒体追更'",
            "title = '关闭并返回媒体追更'",
            "returnTo === '/rss#watchlist'",
            "label = '返回收藏清单'",
            "title = '关闭并返回收藏清单'",
            "returnTo === '/rss#calendar'",
            "label = '返回追更日历'",
            "title = '关闭并返回追更日历'",
            "syncDetailCloseCopy()",
            "window.history.back()",
            "window.location.assign(returnTo)",
            "window.history.replaceState",
            "const initialDetail = detailIdentityFromLocation()",
            "if (initialDetail) openDetail(initialDetail, null)",
            "const resolvedItem =",
            "card?.querySelector('.discovery-map-state')",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(
                r"function closeDetailDialog\(\).*?elements\.dialog\.close",
                re.S,
            ),
        )
        self.assertRegex(
            self.script,
            re.compile(
                r"function finishDetailDialogClose\([^)]*\).*?"
                r"elements\.dialogBody\.replaceChildren\(\).*?leaveDetailLocation\(\).*?"
                r"flushPendingResourceNotifications\(\)",
                re.S,
            ),
        )
        self.assertRegex(
            self.script,
            re.compile(
                r"elements\.dialog\.addEventListener\('close'.*?"
                r"finishDetailDialogClose\(detailRequestId\)",
                re.S,
            ),
        )
        self.assertRegex(
            self.script,
            re.compile(
                r"elements\.dialog\.addEventListener\('cancel'.*?"
                r"event\.preventDefault\(\).*?closeDetailDialog\(\)",
                re.S,
            ),
        )
        self.assertIn("state.dialogCloseRequestIds.push(detailRequestId)", self.script)
        self.assertIn("detailRequestId !== state.detailRequestId", self.script)

    def test_infinite_scroll_has_single_flight_disconnect_and_manual_fallback(self):
        for contract in (
            "new IntersectionObserver",
            "rootMargin: '600px 0px'",
            "observer.observe(elements.sentinel)",
            "function disconnectInfiniteScroll()",
            "function connectInfiniteScroll()",
            "async function loadNextPage",
            "if (state.loadingMore || state.loading || !state.hasMore)",
            "typeof window.IntersectionObserver !== 'function'",
            "elements.loadMoreRow.hidden = false",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"function disconnectInfiniteScroll\(\).*?\.disconnect\(\)", re.S),
        )
        self.assertRegex(
            self.script,
            re.compile(r"function cancelActiveDiscoveryLoad\(\).*?disconnectInfiniteScroll\(\)", re.S),
        )
        self.assertRegex(
            self.script,
            re.compile(r"activateTab\(button\).*?cancelActiveDiscoveryLoad\(\)", re.S),
        )

    def test_append_deduplicates_and_exposes_local_retry_without_clearing_cards(self):
        for contract in (
            "function mergeUniqueItems",
            "new Set(",
            "itemKey(item)",
            "appendError:",
            "showPaginationControl",
            "loadActive({preserveContent: true, append: true, requestedPage})",
            "state.page = requestedPage",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"if \(append\).*?mergeUniqueItems", re.S),
        )
        self.assertNotRegex(
            self.script,
            re.compile(r"loadNextPage[\s\S]{0,1400}elements\.grid\.replaceChildren\(\)"),
        )

    def test_detail_resource_search_uses_safe_dom_and_trusted_result_ids(self):
        for contract in (
            "function resourceSearchPayload",
            "function resourceSearchLabel",
            "original_title",
            "'/api/indexers/search'",
            "'/api/indexers/download'",
            "const downloadResultId = currentResult.downloadResultId || resultId",
            "JSON.stringify({result_id: downloadResultId, target})",
            "target",
            "site_name",
            "size_text",
            "seeders",
            "leechers",
            "downloads",
            "published_at",
        ):
            self.assertIn(contract, self.script)
        self.assertIn("element.textContent = String(text)", self.script)
        self.assertNotIn(".innerHTML", self.script)
        self.assertNotIn("insertAdjacentHTML", self.script)

    def test_resource_search_posts_structured_media_titles_without_concatenating_year(self):
        for contract in (
            "function resourceSearchPayload",
            "original_title:",
            "english_title:",
            "aliases,",
            "media_type:",
            "method: 'POST'",
            "'Content-Type': 'application/json'",
            "JSON.stringify(searchPayload)",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn("function resourceSearchQuery", self.script)
        self.assertNotRegex(
            self.script,
            re.compile(r"INDEXER_SEARCH_PATH.*?queryString\(\{q:", re.S),
        )

    def test_resource_rows_have_independent_qb_and_guangya_busy_actions(self):
        for contract in (
            "function resourceActionButton",
            "discovery-resource-action-head",
            "discovery-resource-action-label",
            "discovery-resource-action-buttons",
            "actions.append(actionHead, actionButtons)",
            "'qBittorrent'",
            "'qb'",
            "'光鸭'",
            "'guangya'",
            "button.setAttribute('aria-busy', 'true')",
            "button.disabled = true",
            "button.disabled = false",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(
                r"resourceActionButton\([^\n]+?'qBittorrent'[^\n]+?'qb'.*?"
                r"resourceActionButton\([^\n]+?'光鸭'[^\n]+?'guangya'",
                re.S,
            ),
        )
        self.assertNotIn("copy.append(itemStatus)", self.script)

    def test_resource_results_support_selection_batch_feedback_and_site_statuses(self):
        for contract in (
            "resourceResultsEnabled:",
            "root.dataset.resourceResultsEnabled !== 'false'",
            "selectedResourceIds:",
            "function resourceBulkToolbar",
            "function submitResourceBatch",
            "data-resource-select-all",
            "allSelected ? '清除选择' : '全选当前页'",
            "data-resource-batch-target",
            "data-resource-batch-summary",
            "'both'",
            "'/api/indexers/download/batch'",
            "site_statuses",
            "function resourceSiteStatuses",
            "discovery-resource-item-status",
            "window.appAlert",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn("data-resource-clear", self.script)

    def test_resource_site_status_exposes_query_diagnostics_without_visible_width_growth(self):
        for contract in (
            "function resourceSiteDiagnostic",
            "site?.query",
            "site?.attempts",
            "chip.title = accessibleLabel",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"const accessibleLabel = .*?resourceSiteDiagnostic\(site\)", re.S),
        )

    def test_all_enabled_site_chips_filter_visible_results_without_refetching(self):
        for contract in (
            "activeResourceSiteId:",
            "function activeResourceSiteName",
            "function syncResourceHeadTitle",
            "function visibleResourceResults",
            "function renderResourceResultsList",
            "function setActiveResourceSite",
            "data-resource-site-filter",
            "button.setAttribute('aria-pressed'",
            "row.dataset.resourceSiteId",
            "createFilterButton('', `全部 ${state.resourceResults.size}`",
            "const createFilterButton = (siteId, label, accessibleLabel, status = 'success')",
            "if (status !== 'disabled' && siteId)",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"function setActiveResourceSite\([^)]*\)[\s\S]*?renderResourceResultsList\(\)[\s\S]*?syncResourceHeadTitle\(\)[\s\S]*?syncResourceControls\(\)", re.S),
        )
        self.assertNotRegex(
            self.script,
            re.compile(r"function setActiveResourceSite\([^)]*\)[\s\S]{0,900}(?:INDEXER_SEARCH_PATH|loadResources\()", re.S),
        )
        self.assertRegex(
            self.script,
            re.compile(r"const downloadableIds = visibleResourceResults\(\)[\s\S]*?\.filter\(isDownloadableResult\)", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-resource-site-status\.is-filter\[aria-pressed=\"true\"\]\s*\{", re.S),
        )

    def test_resource_workbench_keeps_media_context_compact_and_layout_stable(self):
        for contract in (
            "function resourceMediaHeader",
            "discovery-resource-media-header",
            "discovery-resource-panel",
            "panel.append(mediaHeader, sites, head, list, pagination, resourceBulkToolbar(), notice)",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-panel\s*\{[^}]*"
                r"display:\s*flex[^}]*"
                r"flex-direction:\s*column",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-list\s*\{[^}]*min-height:\s*0[^}]*"
                r"grid-auto-rows:\s*max-content[^}]*overflow-y:\s*visible",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-row\s*\{[^}]*min-height:\s*136px[^}]*"
                r"height:\s*max-content",
                re.S,
            ),
        )

    def test_resource_sorting_is_stable_and_refreshes_server_side_candidate_window(self):
        for contract in (
            "const RESOURCE_SORT_OPTIONS",
            "['published_desc', '发布时间：新到旧']",
            "['relevance_desc', '综合匹配：高到低']",
            "resourceSort: 'relevance_desc'",
            "['episode_desc', '季集号：高到低']",
            "function compareResourceEpisode",
            "function compareResourceResults",
            "function sortedResourceResults",
            "function setResourceSort",
            "list.replaceChildren(...orderedRows)",
            "left.episode_end ?? left.episode",
            "right.episode_end ?? right.episode",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"async function setResourceSort\([^)]*\)[\s\S]{0,900}loadResources\(", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-resource-sort\s*\{[^}]*height:\s*36px[^}]*min-height:\s*36px", re.S),
        )

    def test_resource_mode_hides_redundant_mapping_panel_and_partial_badge(self):
        resource_branch = self.script[
            self.script.index("if (state.resourceResultsEnabled)"):
            self.script.index("const layout = node('div', 'discovery-detail-layout')")
        ]
        self.assertIn("elements.dialogBody.replaceChildren(panel);", resource_branch)
        self.assertNotIn("replaceChildren(panel, mappingPanel)", resource_branch)
        self.assertNotIn("statusBadge('SEARCHING', 'cache')", self.script)
        self.assertNotIn("badge.textContent = payload.partial ? 'PARTIAL'", self.script)

    def test_filtered_resource_rows_override_grid_display_when_hidden(self):
        self.assertIn("row.hidden = !visibleIds.has", self.script)
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-row\[hidden\]\s*\{[^}]*display:\s*none",
                re.S,
            ),
        )

    def test_resource_panel_and_indexer_request_are_guarded_by_root_switch(self):
        self.assertRegex(
            self.script,
            re.compile(
                r"function renderDetail\([^)]*\).*?"
                r"if \(state\.resourceResultsEnabled\)\s*\{\s*"
                r"const panel = resourcePanel\(item,\s*detail",
                re.S,
            ),
        )
        self.assertRegex(
            self.script,
            re.compile(
                r"renderDetail\([^;]+;\s*"
                r"if \(state\.resourceResultsEnabled\)\s*\{\s*"
                r"(?:if \([^)]*\)\s*\{\s*focusResourceWorkbench\(\);\s*\}\s*)?"
                r"(?:const\s+\w+\s*=\s*)?await loadResources\(",
                re.S,
            ),
        )

    def test_resource_search_retry_is_single_flight_and_rejects_stale_responses(self):
        for contract in (
            "resourceSearchController:",
            "resourceSearchRequestId:",
            "function beginResourceSearch",
            "state.resourceSearchController?.abort()",
            "resourceSearchRequestId !== state.resourceSearchRequestId",
            "function cancelResourceSearch",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn(
            "loadResources(item, detail, state.detailController?.signal",
            self.script,
        )

    def test_resource_selection_is_bounded_to_fifty_and_results_are_deduplicated(self):
        for contract in (
            "const RESOURCE_SELECTION_LIMIT = 50",
            "function setResourceSelected",
            ".slice(0, RESOURCE_SELECTION_LIMIT)",
            "最多选择 ${RESOURCE_SELECTION_LIMIT} 项",
            "function uniqueResourceResults",
            "uniqueResourceResults(extractItems(payload))",
        ):
            self.assertIn(contract, self.script)

    def test_dialog_responsive_geometry_suppresses_scrollbars_and_zeroes_bulk_bottom(self):
        for contract in (
            "body.discovery-modal-open",
            "body:has(.discovery-dialog[open])",
            "scrollbar-width: none",
            "-ms-overflow-style: none",
            ".discovery-resource-sites::-webkit-scrollbar",
        ):
            self.assertIn(contract, self.styles)
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-bulk\s*\{[^}]*"
                r"position:\s*sticky[^}]*"
                r"bottom:\s*0[^}]*"
                r"flex:\s*0 0 auto[^}]*"
                r"margin-bottom:\s*0",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"@media \(max-width:\s*900px\)\s*\{[\s\S]*?"
                r"\.discovery-resource-sites\s*\{[^}]*scrollbar-width:\s*none[\s\S]*?"
                r"\.discovery-resource-bulk\s*\{[^}]*bottom:\s*0[^}]*flex:\s*0 0 auto[^}]*margin-bottom:\s*0",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"@media \(max-width:\s*560px\)\s*\{[\s\S]*?"
                r"\.discovery-resource-sites\s*\{[^}]*scrollbar-width:\s*none[\s\S]*?"
                r"\.discovery-resource-bulk\s*\{[^}]*bottom:\s*0[^}]*flex:\s*0 0 auto[^}]*margin-bottom:\s*0",
                re.S,
            ),
        )
        self.assertIn("document.body.classList.add('discovery-modal-open')", self.script)
        self.assertIn("document.body.classList.remove('discovery-modal-open')", self.script)


    def test_batch_items_use_local_summary_and_terminal_results_clear_selection(self):
        for contract in (
            "function normalizeResourceBatchItems",
            "function summarizeResourceBatchItems",
            "function isCompleteResourceSuccess",
            "function isTerminalResourceSelection",
            "asArray(item.failed).length > 0",
            "summary.partial > 0",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn("payload.summary ||", self.script)

    def test_partial_summary_is_separate_visible_and_warns(self):
        for contract in (
            "review_required: 0",
            "else if (item.status === 'partial')",
            "summary.partial += 1",
            "else if (item.status === 'manual_review')",
            "summary.review_required += 1",
            "部分 ${summary.partial}",
            "待核对 ${summary.review_required}",
            "summary.partial > 0 || summary.review_required > 0 ? 'warning'",
        ):
            self.assertIn(contract, self.script)
        self.assertNotRegex(
            self.script,
            re.compile(r"summary\.failed \+= 1;\s*if \(item\.status === 'partial'\) summary\.partial \+= 1"),
        )

    def test_resource_terminal_failures_clear_selection_without_replay_promises(self):
        for contract in (
            "const RESOURCE_TERMINAL_STATUSES = new Set(['expired', 'request_unknown', 'manual_review'])",
            "RESOURCE_TERMINAL_STATUSES.has(item?.status)",
            "submitted.has('qb') && submitted.has('guangya')",
            "请核对下载列表/目标状态，必要时重新检索后人工处理",
            "提交状态未知，先核对下载列表；不要直接重复提交",
            "资源结果已过期，请刷新或重新检索",
            "['资源结果已过期', '资源结果不存在'].includes(item.error)",
            "|| summary.review_required > 0",
            "`${countsMessage}；${RESOURCE_MANUAL_REVIEW_MESSAGE}`",
            "normalizeResourceBatchItems(resultKeys, payload.items, true, rowIds)",
            "resourceSubmissionState({",
            "}, false, state.resourceSubmitState.get(key))",
        ):
            self.assertIn(contract, self.script)
        self.assertIn("function resourceResultTerminal", self.script)
        self.assertIn("!resourceResultTerminal(resultId)", self.script)
        self.assertNotIn("资源提交失败，可保留选择后重试", self.script)
        self.assertNotIn("批量提交失败，请重试", self.script)
        resubmit_start = self.script.index("async function resubmitResourceRequest")
        duplicate_start = self.script.index("function resourceDuplicateNotification", resubmit_start)
        resubmit_source = self.script[resubmit_start:duplicate_start]
        self.assertIn("beginResourceSubmission(state.detailRequestId, [resourceKey])", resubmit_source)
        self.assertIn("resourceSubmissionContextActive(submission)", resubmit_source)
        self.assertIn("notifyResourceCompletion(notification, submission)", resubmit_source)

    def test_resource_submissions_use_independent_lifecycle_and_deferred_global_alert(self):
        for contract in (
            "resourceSubmissionRequests: new Map()",
            "pendingResourceNotifications:",
            "function beginResourceSubmission",
            "function resourceSubmissionContextActive",
            "function renderResourceNotice",
            "function flushPendingResourceNotification",
            "data-resource-notice",
            "void flushPendingResourceNotifications()",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn("setTimeout(flushPendingResourceNotifications", self.script)
        batch_start = self.script.index("async function submitResourceBatch")
        single_start = self.script.index("function resourceActionButton", batch_start)
        row_start = self.script.index("function resourceRow", single_start)
        self.assertNotIn("state.detailController?.signal", self.script[batch_start:single_start])
        self.assertNotIn("state.detailController?.signal", self.script[single_start:row_start])

    def test_site_error_message_is_accessible_without_title_and_medium_track_is_stable(self):
        self.assertIn("const accessibleLabel", self.script)
        self.assertIn("node('span', 'sr-only', site.message)", self.script)
        self.assertRegex(
            self.styles,
            re.compile(
                r"@media \(max-width:\s*900px\).*?"
                r"\.discovery-resource-sites\s*\{[^}]*"
                r"flex-wrap:\s*nowrap[^}]*overflow-x:\s*auto",
                re.S,
            ),
        )

    def test_site_status_track_and_failure_filters_are_keyboard_accessible(self):
        for contract in (
            "region.tabIndex = 0",
            "region.setAttribute('aria-label'",
            "region.addEventListener('keydown'",
            "event.key === 'ArrowLeft'",
            "event.key === 'ArrowRight'",
            "region.scrollBy(",
            "chip.addEventListener('focus', syncVisibleMessage)",
            "button.type = 'button'",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(r"if \(status !== 'disabled' && siteId\)[\s\S]*?createFilterButton\(", re.S),
        )
        # 键盘焦点由全局中性描边提供，站点状态不再自带琥珀色焦点框。
        self.assertNotRegex(self.styles, re.compile(r"\.discovery-resource-site-status[^{]*:focus-visible\s*\{[^}]*outline:", re.S))

    def test_failure_detail_and_single_site_retry_use_stable_detail_strip(self):
        for contract in (
            "discovery-resource-sites-frame",
            "discovery-resource-site-details",
            "discovery-resource-site-message",
            "detailMessages.set(chip, message)",
            "chip.addEventListener('focus', syncVisibleMessage)",
            "chip.addEventListener('blur', () => window.requestAnimationFrame(syncVisibleMessage))",
            "message.contains(document.activeElement)",
            "chip.addEventListener('mouseenter'",
            "chip.addEventListener('mouseleave'",
            "message.classList.toggle('is-visible'",
            "data-resource-site-retry",
            "function retryResourceSite",
            "searchPayload.sites = [siteId]",
            "其他源站结果已保留",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-sites-frame\s*\{[^}]*"
                r"display:\s*flex[^}]*flex-direction:\s*column",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-site-details\s*\{[^}]*"
                r"display:\s*none",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-site-details\.is-visible\s*\{[^}]*"
                r"display:\s*flex",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-site-message\.is-visible\s*\{[^}]*"
                r"display:\s*flex",
                re.S,
            ),
        )

    def test_full_failure_is_not_partial(self):
        for contract in (
            "const hasFailedTargets = asArray(item.failed).length > 0",
            "item.status === 'partial' || (item.ok === true && hasFailedTargets)",
            "function isTerminalResourceSelection",
            "RESOURCE_TERMINAL_STATUSES.has(item?.status)",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn(
            "item.status === 'partial' || asArray(item.failed).length > 0",
            self.script,
        )

    def test_active_detail_uses_in_dialog_notice_without_duplicate_global_queue(self):
        for contract in (
            'id="discovery-dialog-notice"',
            'id="discovery-dialog-notice-title"',
            'id="discovery-dialog-notice-text"',
            'id="discovery-dialog-notice-actions"',
            'id="discovery-dialog-notice-close"',
            'data-discovery-dialog-notice',
        ):
            self.assertIn(contract, self.template)
        self.assertNotIn('RESOURCE DISPATCH', self.template)
        for contract in (
            "const DIALOG_NOTICE_SUCCESS_MS = 4000",
            "const INDEXER_DOWNLOAD_RESUBMIT_PATH = '/api/indexers/download/resubmit'",
            "function showDialogNotification",
            "function hideDialogNotification",
            "function resourceDuplicateNotification",
            "function resubmitResourceRequest",
            "state.dialogNoticeTimer",
            "notification.type === 'success'",
            "elements.dialogNotice.hidden = false",
            "elements.dialogNoticeClose.addEventListener('click', hideDialogNotification)",
        ):
            self.assertIn(contract, self.script)
        self.assertRegex(
            self.script,
            re.compile(
                r"if \(resourceSubmissionContextActive\(submission\)\) \{.*?"
                r"showDialogNotification\(notification\);.*?"
                r"announce\(notification\.message\);.*?return;.*?\}.*?"
                r"state\.pendingResourceNotifications\.push\(notification\)",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-dialog-notice\s*\{[^}]*position:\s*absolute[^}]*"
                r"z-index:[^;}]+",
                re.S,
            ),
        )
        self.assertIn('.discovery-dialog-notice[hidden]', self.styles)
        self.assertIn('.discovery-dialog-notice-actions[hidden]', self.styles)
        self.assertIn('.discovery-dialog-notice-action.is-primary', self.styles)
        self.assertIn('@media (prefers-reduced-motion: reduce)', self.styles)

    def test_pending_global_notifications_are_fifo_and_flushed_serially(self):
        for contract in (
            "pendingResourceNotifications: []",
            "resourceNotificationFlushPromise:",
            "state.pendingResourceNotifications.push(notification)",
            "state.pendingResourceNotifications.shift()",
            "while (state.pendingResourceNotifications.length",
            "await window.appAlert?.(notification)",
            "async function flushPendingResourceNotifications",
        ):
            self.assertIn(contract, self.script)
        self.assertNotIn("state.pendingResourceNotification = notification", self.script)

    def test_batch_excludes_selected_results_already_submitting(self):
        for contract in (
            "function resourceResultSubmitting",
            "!resourceResultSubmitting(resultId)",
            "正在提交的资源",
            "const busyResultIds",
            "const readySelectedIds",
        ):
            self.assertIn(contract, self.script)

    def test_discovery_controls_do_not_add_colored_focus_rings(self):
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-page\s+:is\(input\.form-input,\s*select\.form-select\):focus-visible\s*\{[^}]*outline:\s*none;", re.S),
        )
        self.assertNotRegex(
            self.styles,
            re.compile(r"\.discovery-page[^{}]*:focus[^{}]*\{[^}]*box-shadow:[^;]*var\(--accent", re.S),
        )
        # 控件的绿色双框已删除，键盘焦点统一画中性描边。
        self.assertIn(":focus-visible { outline: 2px solid color-mix(in srgb, currentColor 40%, transparent);", self.styles)

    def test_css_reserves_control_height_and_contains_mobile_resource_rows(self):
        for selector in (
            ".discovery-search-form",
            ".discovery-search-input",
            ".discovery-page-sentinel",
            ".discovery-resource-panel",
            ".discovery-resource-bulk",
            ".discovery-resource-row",
            ".discovery-resource-item-status",
            ".discovery-resource-actions",
        ):
            self.assertIn(selector, self.styles)
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-dialog\s*\{[^}]*width:\s*min\(1180px,\s*calc\(100vw - 48px\)\)",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-resource-bulk\s*\{[^}]*min-height:\s*48px", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-search-form\s*\{[^}]*min-height:\s*40px", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-resource-row\s*\{[^}]*min-width:\s*0", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(r"\.discovery-resource-action\s*\{[^}]*min-height:\s*38px", re.S),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-copy h4\s*\{[^}]*-webkit-line-clamp:\s*2",
                re.S,
            ),
        )
        self.assertRegex(
            self.styles,
            re.compile(
                r"\.discovery-resource-actions\s*\{[^}]*border-left:\s*1px solid",
                re.S,
            ),
        )
        discovery_start = self.styles.index("/* Discovery / 媒体探索 */")
        mobile_start = self.styles.index("@media (max-width: 560px)", discovery_start)
        mobile_end = self.styles.index("@media (prefers-reduced-motion: reduce)", mobile_start)
        self.assertGreater(mobile_end, mobile_start)
        mobile_body = self.styles[mobile_start:mobile_end]
        self.assertIn(".discovery-search-form", mobile_body)
        self.assertIn(".discovery-resource-row", mobile_body)
        self.assertIn(".discovery-resource-actions", mobile_body)
        self.assertIn("grid-template-columns: 1fr", mobile_body)
        self.assertRegex(
            mobile_body,
            re.compile(r"\.discovery-resource-list\s*\{[^}]*grid-auto-rows:\s*max-content", re.S),
        )
        self.assertRegex(
            mobile_body,
            re.compile(r"\.discovery-resource-row\s*\{[^}]*min-height:\s*104px", re.S),
        )
        self.assertNotRegex(
            mobile_body,
            re.compile(r"\.discovery-resource-row\s*\{[^}]*min-height:\s*0(?:px)?[;}]", re.S),
        )


class DiscoveryResourceSiteFilterContractTests(unittest.TestCase):
    def setUp(self):
        self.script = SCRIPT.read_text(encoding="utf-8")

    def test_independent_btbtla_filter_has_no_combined_fallback_mapping(self):
        self.assertNotIn("__combined_btbtla_1lou__", self.script)
        self.assertNotIn("fallback_site_id", self.script)
        self.assertNotIn("entry.status === 'fallback'", self.script)
        self.assertIn("const siteName = resourceSiteName(siteId, site.site_name);", self.script)
        self.assertRegex(self.script, re.compile(r"createFilterButton\(\s*siteId,", re.S))


@unittest.skipIf(sync_playwright is None, "未安装 Playwright")
class DiscoveryResourceSiteFilterBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        cls.playwright = cls.enterClassContext(sync_playwright())
        executable = next(
            (
                path
                for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
                if (path := shutil.which(name))
            ),
            None,
        )
        if not executable:
            raise unittest.SkipTest("未找到可用的本机 Chrome/Chromium")
        cls.browser = cls.playwright.chromium.launch(
            executable_path=executable,
            headless=True,
            args=["--no-sandbox"],
        )
        cls.addClassCleanup(cls.browser.close)
        cls.script = SCRIPT.read_text(encoding="utf-8")
        cls.dialog = PROFILE_DIALOG.read_text(encoding="utf-8")
        cls.styles = (ROOT / "app/static/css/main.css").read_text(encoding="utf-8")

    def open_resource_panel(self, payload, *, next_payload=None, width=390):
        html = f"""<!doctype html>
        <html><head><meta name="viewport" content="width=device-width, initial-scale=1">
        <style>{self.styles}</style></head><body>
        <a id="profileLink" data-media-profile-link
           href="/discovery?detail_provider=tmdb&amp;detail_type=movie&amp;detail_id=123">打开条目</a>
        <div data-discovery-root data-discovery-profile-host="true">
            <div hidden>
                <div id="discovery-source-tabs"></div><div id="discovery-filter-region"></div>
                <form id="discovery-search-form"><input id="discovery-search-query"><button id="discovery-search-submit"></button></form>
                <span id="discovery-provider-status"></span><div id="discovery-sections"></div>
                <div id="discovery-grid"></div><div id="discovery-stage"></div>
                <button id="discovery-refresh"></button>
                <div id="discovery-load-more-row"><button id="discovery-load-more"></button></div>
                <div id="discovery-page-sentinel"></div>
            </div>
            <div id="discovery-live"></div>
            {self.dialog}
        </div></body></html>"""
        context = self.browser.new_context(viewport={"width": width, "height": 800})
        self.addCleanup(context.close)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route(
            "http://mediaflux.test/**",
            lambda route: route.fulfill(
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                body=html,
            ),
        )
        page.goto("http://mediaflux.test/discovery", wait_until="domcontentloaded")
        page.evaluate(
            """fixtures => {
                window.__resourceSearchRequests = [];
                window.__discoveryDetail = {detail: {
                    provider: 'tmdb', media_type: 'movie', external_id: '123',
                    tmdb_id: 123, title: '测试影片', year: '2024'
                }};
                window.__resourceSearchPayload = fixtures.initial;
                window.__resourceSearchNextPayload = fixtures.next || fixtures.initial;
                window.renderLucideIcons = () => {};
                window.fetch = async (input, options = {}) => {
                    const url = String(input);
                    window.__resourceSearchRequests.push({
                        url, method: options.method || 'GET', body: options.body || null,
                    });
                    const searchBody = options.body ? JSON.parse(options.body) : {};
                    const body = url.startsWith('/api/discovery/detail/')
                        ? window.__discoveryDetail
                        : url === '/api/indexers/search'
                            ? searchBody.page > 1 ? window.__resourceSearchNextPayload : window.__resourceSearchPayload
                            : {};
                    return new Response(JSON.stringify(body), {headers: {'Content-Type': 'application/json'}});
                };
            }""",
            {"initial": payload, "next": next_payload},
        )
        page.add_script_tag(content=self.script)
        page.locator("#profileLink").click()
        page.locator("[data-resource-site-filter='btbtla']").wait_for()
        page.locator("[data-discovery-resource-list]").wait_for()
        self.assertEqual(page_errors, [])
        return page

    def defer_resource_append_requests(self, page):
        page.evaluate("""() => {
            const originalFetch = window.fetch;
            window.__pendingResourceSearches = [];
            window.__deferredResourceResponses = 0;
            window.fetch = (input, options = {}) => {
                const url = String(input);
                const body = options.body || null;
                const payload = body ? JSON.parse(body) : {};
                if (url === '/api/indexers/search' && payload.page > 1) {
                    window.__resourceSearchRequests.push({
                        url, method: options.method || 'GET', body,
                    });
                    return new Promise(resolve => window.__pendingResourceSearches.push(() => resolve({
                        ok: true,
                        status: 200,
                        headers: new Headers({'Content-Type': 'application/json'}),
                        json: async () => {
                            window.__deferredResourceResponses += 1;
                            return window.__resourceSearchNextPayload;
                        },
                    })));
                }
                return originalFetch(input, options);
            };
        }""")

    def test_native_escape_releases_all_resource_dom_and_quick_reopen_keeps_new_panel(self):
        resources = [
            self.result(f"resource-{index}", "btbtla", "BTBtla", f"https://bt.example/{index}")
            for index in range(100)
        ]
        payload = {
            "items": resources,
            "has_more": True,
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success", "has_more": True},
            ],
        }
        page = self.open_resource_panel(payload)
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 100)

        page.keyboard.press("Escape")
        page.wait_for_function("""() => {
            const dialog = document.querySelector('#discovery-detail-dialog');
            return !dialog.open && document.querySelector('#discovery-detail-body').childElementCount === 0;
        }""")
        self.assertEqual(page.locator("#discovery-detail-body [data-resource-result-id]").count(), 0)

        page.locator("#profileLink").click()
        page.locator("[data-resource-result-id]").nth(99).wait_for()
        page.evaluate("""() => {
            document.querySelector('[data-discovery-dialog-close]').click();
            document.querySelector('#profileLink').dispatchEvent(new MouseEvent('click', {
                bubbles: true, cancelable: true, button: 0,
            }));
        }""")
        page.wait_for_function("""() => document.querySelector('#discovery-detail-dialog').open
            && document.querySelectorAll('#discovery-detail-body [data-resource-result-id]').length === 100""")
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 100)

    def test_old_close_event_cannot_clear_reopened_then_closed_detail(self):
        payload = {
            "items": [self.result("resource-1", "btbtla", "BTBtla", "https://bt.example/1")],
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success"},
            ],
        }
        page = self.open_resource_panel(payload)
        page.evaluate("""() => {
            const dialog = document.querySelector('#discovery-detail-dialog');
            const body = document.querySelector('#discovery-detail-body');
            window.__closeSnapshots = [];
            dialog.addEventListener('close', () => window.__closeSnapshots.push({
                childCount: body.childElementCount,
                firstClass: body.firstElementChild?.className || '',
            }));

            document.querySelector('[data-discovery-dialog-close]').click();
            const link = document.querySelector('#profileLink');
            link.href = '/discovery?detail_provider=tmdb&detail_type=movie&detail_id=456';
            link.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, button: 0}));
            document.querySelector('[data-discovery-dialog-close]').click();
        }""")
        page.wait_for_function("window.__closeSnapshots.length === 2")
        snapshots = page.evaluate("window.__closeSnapshots")
        self.assertGreater(snapshots[0]["childCount"], 0)
        self.assertEqual(snapshots[1]["childCount"], 0)
        self.assertFalse(page.locator("#discovery-detail-dialog").evaluate("el => el.open"))

    def test_stale_append_finally_cannot_reset_resorted_or_reopened_search(self):
        first_page = {
            "items": [self.result("resource-page-1", "btbtla", "BTBtla", "https://bt.example/1")],
            "has_more": True,
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success", "has_more": True},
            ],
        }
        next_page = {
            "items": [self.result("resource-page-2", "btbtla", "BTBtla", "https://bt.example/2")],
            "has_more": False,
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success", "has_more": False},
            ],
        }
        page = self.open_resource_panel(first_page, next_payload=next_page)
        self.defer_resource_append_requests(page)

        load_more = page.locator(".discovery-resource-load-more")
        load_more.click()
        page.wait_for_function("window.__pendingResourceSearches.length === 1")

        request_count = page.evaluate("window.__resourceSearchRequests.length")
        page.locator("[data-resource-sort]").select_option("seeders_desc")
        page.wait_for_function(
            "count => window.__resourceSearchRequests.length === count + 1",
            arg=request_count,
        )
        page.wait_for_function("""() => {
            const button = document.querySelector('.discovery-resource-load-more');
            return button && !button.disabled && button.textContent === '加载更多资源';
        }""")
        load_more.click()
        page.wait_for_function("window.__pendingResourceSearches.length === 2")
        self.assertTrue(load_more.is_disabled())

        page.evaluate("window.__pendingResourceSearches[0]()")
        page.wait_for_function("window.__deferredResourceResponses === 1")
        self.assertTrue(load_more.is_disabled())
        self.assertEqual(load_more.inner_text(), "正在加载更多…")

        page.evaluate("""() => {
            document.querySelector('[data-discovery-dialog-close]').click();
            document.querySelector('#profileLink').dispatchEvent(new MouseEvent('click', {
                bubbles: true, cancelable: true, button: 0,
            }));
        }""")
        page.wait_for_function("""() => document.querySelector('#discovery-detail-dialog').open
            && document.querySelector('#discovery-detail-body [data-resource-result-id]')?.dataset.resourceResultId === 'resource-page-1'""")
        load_more = page.locator(".discovery-resource-load-more")
        load_more.click()
        page.wait_for_function("window.__pendingResourceSearches.length === 3")
        self.assertTrue(load_more.is_disabled())

        page.evaluate("window.__pendingResourceSearches[1]()")
        page.wait_for_function("window.__deferredResourceResponses === 2")
        self.assertTrue(load_more.is_disabled())
        self.assertEqual(load_more.inner_text(), "正在加载更多…")

        page.evaluate("window.__pendingResourceSearches[2]()")
        page.wait_for_function("window.__deferredResourceResponses === 3")
        page.wait_for_function("""() => {
            const button = document.querySelector('.discovery-resource-load-more');
            return button && !button.disabled && button.textContent === '加载更多资源';
        }""")
        self.assertTrue(page.locator("[data-resource-result-id='resource-page-2']").is_visible())

    def open_gallery_cache_fixture(self, width=1100, delayed_section=False):
        from jinja2 import Environment, FileSystemLoader
        env = Environment(loader=FileSystemLoader(ROOT / "app/templates"))
        search_result = re.search(r"{% block content %}(.*?){% endblock %}", TEMPLATE.read_text(), re.S)
        assert search_result is not None
        content = search_result.group(1)
        body = env.from_string(content).render(resource_results_enabled=True, url_for=lambda *args, **kwargs: "#")
        context = self.browser.new_context(viewport={"width": width, "height": 800})
        self.addCleanup(context.close)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        self.addCleanup(lambda: self.assertEqual(errors, []))
        page.route("http://gallery.test/**", lambda route: route.fulfill(content_type="text/html", body=f"<html><head><style>{self.styles}</style></head><body>{body}</body></html>"))
        page.goto("http://gallery.test/discovery")
        page.evaluate("""delayed => {
            window.IntersectionObserver = undefined;
            window.renderLucideIcons = () => {};
            window.__galleryCalls = [];
            const pixel = '/poster.png';
            const cards = (prefix, offset=0, count=20) => Array.from({length:count}, (_,i) => ({
                provider:'tmdb',media_type:'movie',external_id:`${prefix}-${offset+i}`,
                title:`${prefix} 作品 ${offset+i}`,poster_url:pixel,
            }));
            const sections = [{key:'first',title:'首屏',provider:'tmdb',media_type:'movie',category:'popular',items:cards('section',0,12)}];
            if(delayed) sections.push({key:'second',title:'稍后加载',provider:'douban',media_type:'tv',category:'popular',items:[]});
            window.fetch = async input => {
                const url=new URL(String(input),location.href);window.__galleryCalls.push(url.pathname+url.search);
                let data={};
                if(url.pathname==='/api/discovery/sections')data={sections};
                else if(url.pathname.includes('/filters/'))data={filters:[{key:'genre',label:'类型',options:['A','B']}]};
                else if(url.pathname==='/api/discovery/items') {
                    if(delayed && url.searchParams.get('provider')==='douban') {
                        await new Promise(resolve=>window.__releaseSection=resolve);
                        data={items:cards('late',0,12)};
                    } else {
                        const page=Number(url.searchParams.get('page')||1);
                        data={items:cards(url.searchParams.get('genre')||'all',(page-1)*20),has_more:page<2};
                    }
                }
                return new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
            };
        }""", delayed_section)
        # 有效的同源小图；不靠破图移除 img 来通过节点释放断言。
        import base64
        pixel = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j3ioAAAAASUVORK5CYII=')
        page.route("**/poster.png", lambda route: route.fulfill(content_type="image/png", body=pixel))
        page.add_script_tag(content=self.script)
        page.wait_for_function("document.querySelectorAll('#discovery-sections .discovery-card').length >= 12")
        return page

    def test_gallery_releases_hidden_images_and_restores_data_filters_pages_and_scroll(self):
        for width in (1100, 390):
            with self.subTest(width=width):
                page = self.open_gallery_cache_fixture(width)
                page.evaluate("document.querySelector('.discovery-rail').scrollLeft=230")
                rail_offset = page.evaluate("document.querySelector('.discovery-rail').scrollLeft")
                self.assertGreater(rail_offset, 0)
                page.evaluate("document.querySelector('#discovery-tab-tmdb-movie').click()")
                page.wait_for_function("document.querySelectorAll('#discovery-grid .discovery-card').length===20")
                self.assertEqual(page.locator('#discovery-sections img').count(), 0)
                page.evaluate("""() => {const e=document.querySelector('#discovery-filter-region select');e.value='A';e.dispatchEvent(new Event('change',{bubbles:true}));}""")
                page.wait_for_function("document.querySelector('#discovery-grid .discovery-card-title').textContent.startsWith('A ')")
                page.evaluate("document.querySelector('#discovery-load-more').click()")
                page.wait_for_function("document.querySelectorAll('#discovery-grid .discovery-card').length===40 && !document.querySelector('#discovery-search-submit').disabled")
                snapshot = page.evaluate("""() => {
                    window.__oldCard=new WeakRef(document.querySelector('#discovery-grid .discovery-card'));
                    window.scrollTo(0,600);
                    return {keys:[...document.querySelectorAll('#discovery-grid .discovery-card')].map(e=>e.dataset.mediaKey),scrollY,requests:window.__galleryCalls.length};
                }""")
                self.assertGreater(snapshot['scrollY'], 0)
                page.evaluate("document.querySelector('#discovery-tab-sections').click()")
                page.wait_for_function("!document.querySelector('#discovery-sections').hidden")
                self.assertEqual(page.locator('#discovery-grid').evaluate('e=>e.childElementCount'), 0)
                self.assertAlmostEqual(page.evaluate("document.querySelector('.discovery-rail').scrollLeft"), rail_offset, delta=1)
                cdp = page.context.new_cdp_session(page)
                # 单次 GC 不保证回收 WeakRef 目标；真泄漏时多轮后仍存活。
                released = False
                for _ in range(10):
                    cdp.send('HeapProfiler.collectGarbage')
                    released = page.evaluate("window.__oldCard.deref()===undefined")
                    if released:
                        break
                    page.wait_for_timeout(50)
                self.assertTrue(released)
                cdp.detach()
                page.evaluate("document.querySelector('#discovery-tab-tmdb-movie').click()")
                page.wait_for_function("document.querySelectorAll('#discovery-grid .discovery-card').length===40")
                restored = page.evaluate("""() => ({keys:[...document.querySelectorAll('#discovery-grid .discovery-card')].map(e=>e.dataset.mediaKey),scrollY,requests:window.__galleryCalls.length,filter:document.querySelector('#discovery-filter-region select').value})""")
                self.assertEqual(restored['keys'], snapshot['keys'])
                self.assertEqual(restored['filter'], 'A')
                self.assertEqual(restored['requests'], snapshot['requests'])
                self.assertAlmostEqual(restored['scrollY'], snapshot['scrollY'], delta=1)
                self.assertEqual(page.locator('#discovery-sections img').count(), 0)
                page.close()

    def test_section_hydration_reuses_unchanged_cards_and_keeps_horizontal_position(self):
        page = self.open_gallery_cache_fixture(delayed_section=True)
        page.wait_for_function("typeof window.__releaseSection==='function'")
        before = page.evaluate("""() => {
            const shelf=document.querySelector('.discovery-shelf');
            shelf.querySelector('.discovery-rail').scrollLeft=245;
            window.__firstCard=shelf.querySelector('.discovery-card');
            const box=window.__firstCard.getBoundingClientRect();
            return {scroll:shelf.querySelector('.discovery-rail').scrollLeft,width:box.width,height:box.height};
        }""")
        page.evaluate("window.__releaseSection()")
        page.wait_for_function("document.querySelectorAll('.discovery-shelf')[1].querySelectorAll('.discovery-card').length===12")
        after = page.evaluate("""() => {
            const shelf=document.querySelector('.discovery-shelf'), card=shelf.querySelector('.discovery-card'),box=card.getBoundingClientRect();
            return {same:card===window.__firstCard,scroll:shelf.querySelector('.discovery-rail').scrollLeft,width:box.width,height:box.height};
        }""")
        self.assertTrue(after.pop('same'))
        self.assertEqual(after, before)

    def open_filter_controls(self, width=320):
        html = f"""<!doctype html>
        <html><head><meta name="viewport" content="width=device-width, initial-scale=1">
        <style>{self.styles}</style></head><body>
        <div class="discovery-page" data-discovery-root style="width:{width}px">
            <section class="discovery-control-deck">
                <div class="discovery-source-tabs" id="discovery-source-tabs" role="tablist">
                    <button type="button" role="tab" id="sections-tab" aria-selected="true"
                        data-mode="sections" data-provider="all" data-media-type="all">排期</button>
                    <button type="button" role="tab" id="items-tab" aria-selected="false" tabindex="-1"
                        data-mode="items" data-provider="tmdb" data-media-type="movie">电影</button>
                </div>
                <div class="discovery-toolbar">
                    <form id="discovery-search-form" class="discovery-search-form">
                        <div class="discovery-search-field">
                            <input class="form-input discovery-search-input" id="discovery-search-query" type="search">
                            <button id="discovery-search-submit" class="discovery-search-submit" type="submit">搜索</button>
                        </div>
                    </form>
                    <div class="discovery-filter-region" id="discovery-filter-region" aria-label="探索筛选条件" hidden></div>
                    <div class="discovery-toolbar-meta">
                        <span class="discovery-provider-status" id="discovery-provider-status" role="status"></span>
                        <button id="discovery-refresh" class="discovery-refresh" type="button">刷新</button>
                    </div>
                </div>
            </section>
            <div id="discovery-live" role="status" aria-live="polite"></div>
            <section id="discovery-stage" role="tabpanel" aria-label="探索内容">
                <div id="discovery-sections"></div>
                <div id="discovery-grid" hidden></div>
                <div id="discovery-page-sentinel"></div>
                <div id="discovery-load-more-row" hidden><button id="discovery-load-more" type="button"><span>调取下一卷</span></button></div>
            </section>
            {self.dialog}
        </div></body></html>"""
        context = self.browser.new_context(viewport={"width": width, "height": 480})
        self.addCleanup(context.close)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.set_content(html)
        page.evaluate("""() => {
            window.renderLucideIcons = () => {};
            window.fetch = async input => {
                const path = String(input);
                const body = path === '/api/discovery/sections'
                    ? {sections: []}
                    : path.startsWith('/api/discovery/filters/')
                        ? {filters: [
                            {key: 'type', label: '类型', all_label: '全部类型', options: ['电影', '剧集']},
                            {key: 'language', label: '语言', all_label: '全部语言', options: ['中文', 'English']},
                            {key: 'sort', label: '排序', all_label: '默认排序', options: ['最新']},
                        ]}
                        : path.startsWith('/api/discovery/items?') ? {items: []} : {};
                return new Response(JSON.stringify(body), {headers: {'Content-Type': 'application/json'}});
            };
        }""")
        page.add_script_tag(content=self.script)
        page.locator("#items-tab").click()
        page.locator("#discovery-filter-region .discovery-filter-control select").first.wait_for()
        page.wait_for_function("document.querySelectorAll('#discovery-filter-region .discovery-filter-control select').length === 3")
        self.assertEqual(page_errors, [])
        return page

    @staticmethod
    def result(result_id, site_id, site_name, source_url):
        return {
            "result_id": result_id,
            "site_id": site_id,
            "site_name": site_name,
            "title": f"{site_name} release",
            "source_url": source_url,
        }

    def test_independent_btbtla_filter_keeps_result_identity(self):
        payload = {
            "items": [
                self.result("bt-result-1", "btbtla", "BTBtla", "https://bt.example/item/1"),
                self.result("other-result-3", "other", "Other", "https://other.example/item/3"),
            ],
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success"},
                {"site_id": "other", "site_name": "Other", "status": "success"},
            ],
        }
        page = self.open_resource_panel(payload)
        filters = page.locator("[data-resource-site-filter]")
        self.assertEqual(
            filters.evaluate_all("nodes => nodes.map(node => node.dataset.resourceSiteFilter)"),
            ["", "btbtla", "other"],
        )
        comprehensive = page.locator("[data-resource-site-filter='btbtla']")
        self.assertEqual(comprehensive.inner_text(), "BTBtla 1")

        rows = page.locator("[data-resource-result-id]")
        self.assertEqual(
            rows.evaluate_all("nodes => nodes.map(node => [node.dataset.resourceResultId, node.dataset.resourceSiteId])"),
            [["bt-result-1", "btbtla"], ["other-result-3", "other"]],
        )
        comprehensive.click()
        self.assertTrue(page.locator("[data-resource-result-id='bt-result-1']").is_visible())
        self.assertFalse(page.locator("[data-resource-result-id='other-result-3']").is_visible())
        self.assertIn("（BTBtla）", page.locator(".discovery-resource-head h3").inner_text())
        self.assertEqual(
            page.locator("[data-resource-result-id] .discovery-resource-source-link").evaluate_all(
                "nodes => nodes.map(node => node.href)"
            ),
            [
                "https://bt.example/item/1",
                "https://other.example/item/3",
            ],
        )
        self.assertEqual(page.evaluate("window.__resourceSearchRequests.length"), 2)

    def test_btbtla_filter_keeps_global_pagination_and_real_site_ids(self):
        first_page = {
            "items": [
                self.result("bt-result-p1", "btbtla", "BTBtla", "https://bt.example/p1"),
                self.result("nyaa-result-p1", "nyaa", "Nyaa", "https://nyaa.example/p1"),
            ],
            "has_more": True,
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success", "has_more": True},
                {"site_id": "nyaa", "site_name": "Nyaa", "status": "success", "has_more": True},
            ],
        }
        second_page = {
            "items": [
                self.result("bt-result-p2", "btbtla", "BTBtla", "https://bt.example/p2"),
                self.result("nyaa-result-p2", "nyaa", "Nyaa", "https://nyaa.example/p2"),
            ],
            "has_more": False,
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "success", "has_more": False},
                {"site_id": "nyaa", "site_name": "Nyaa", "status": "success", "has_more": False},
            ],
        }
        page = self.open_resource_panel(first_page, next_payload=second_page)
        page.locator("[data-resource-site-filter='btbtla']").click()
        page.locator(".discovery-resource-load-more").click()
        page.wait_for_function("window.__resourceSearchRequests.length === 3")
        request = page.evaluate("window.__resourceSearchRequests[2]")
        request_payload = json.loads(request["body"])
        self.assertEqual(request["url"], "/api/indexers/search")
        self.assertEqual(request_payload["page"], 2)
        self.assertEqual(request_payload["sites"], ["btbtla", "nyaa"])

        # 请求已发出不等于真实 Response 的 JSON 已解析并渲染。
        page.locator("[data-resource-result-id='bt-result-p2']").wait_for(state="visible")
        self.assertTrue(page.locator("[data-resource-result-id='bt-result-p2']").is_visible())
        self.assertFalse(page.locator("[data-resource-result-id='nyaa-result-p2']").is_visible())
        self.assertEqual(
            page.locator("[data-resource-result-id]").evaluate_all(
                "nodes => nodes.map(node => [node.dataset.resourceResultId, node.dataset.resourceSiteId])"
            ),
            [
                ["bt-result-p1", "btbtla"], ["nyaa-result-p1", "nyaa"],
                ["bt-result-p2", "btbtla"], ["nyaa-result-p2", "nyaa"],
            ],
        )

        page.locator("[data-resource-site-filter='']").click()
        self.assertTrue(page.locator("[data-resource-result-id='nyaa-result-p2']").is_visible())
        self.assertEqual(
            page.locator("[data-resource-result-id='nyaa-result-p2']").get_attribute("data-resource-site-id"),
            "nyaa",
        )

    def test_site_errors_and_retries_remain_independent(self):
        payload = {
            "items": [self.result("other-result", "other", "Other", "https://other.example/item")],
            "site_statuses": [
                {
                    "site_id": "btbtla", "site_name": "BTBtla", "status": "error",
                    "message": "BTBtla 独立错误", "retryable": True,
                },
                {"site_id": "nyaa", "site_name": "Nyaa", "status": "error", "message": "Nyaa 独立错误", "retryable": True},
                {"site_id": "other", "site_name": "Other", "status": "success"},
            ],
        }
        page = self.open_resource_panel(payload)
        filters = page.locator("[data-resource-site-filter]")
        self.assertEqual(
            filters.evaluate_all("nodes => nodes.map(node => node.dataset.resourceSiteFilter)"),
            ["", "btbtla", "nyaa", "other"],
        )
        btbtla = page.locator("[data-resource-site-filter='btbtla']")
        nyaa = page.locator("[data-resource-site-filter='nyaa']")
        self.assertEqual(btbtla.locator("span").first.inner_text(), "BTBtla 失败")
        text_content = btbtla.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("BTBtla 独立错误", text_content)
        text_content = nyaa.get_attribute("title")
        assert text_content is not None
        self.assertIn("Nyaa 独立错误", text_content)
        btbtla.focus()
        details = page.locator(".discovery-resource-site-details.is-visible")
        self.assertIn("BTBtla 独立错误", details.inner_text())
        self.assertEqual(
            page.locator("[data-resource-site-retry]").evaluate_all(
                "nodes => nodes.map(node => node.dataset.resourceSiteRetry)"
            ),
            ["btbtla", "nyaa"],
        )
        for site_id, chip, name in (("btbtla", btbtla, "BTBtla"), ("nyaa", nyaa, "Nyaa")):
            chip.focus()
            self.assertIn(f"{name}：{name} 独立错误", details.inner_text())
            retry = page.locator(f'[data-resource-site-retry="{site_id}"]')
            self.assertTrue(retry.is_visible())
            request_count = page.evaluate("window.__resourceSearchRequests.length")
            retry.click()
            page.wait_for_function(
                "count => window.__resourceSearchRequests.length === count + 1",
                arg=request_count,
            )
            request = page.evaluate("window.__resourceSearchRequests.at(-1)")
            self.assertEqual(request["url"], "/api/indexers/search")
            self.assertEqual(json.loads(request["body"])["sites"], [site_id])

    def test_empty_and_disabled_states_keep_direct_site_statuses(self):
        payload = {
            "items": [],
            "site_statuses": [
                {"site_id": "btbtla", "site_name": "BTBtla", "status": "empty", "message": "没有匹配项"},
                {"site_id": "nyaa", "site_name": "Nyaa", "status": "disabled", "message": "站点未启用"},
            ],
        }
        page = self.open_resource_panel(payload)
        filters = page.locator("[data-resource-site-filter]")
        self.assertEqual(
            filters.evaluate_all("nodes => nodes.map(node => node.dataset.resourceSiteFilter)"),
            ["", "btbtla"],
        )
        btbtla = page.locator("[data-resource-site-filter='btbtla']")
        self.assertEqual(btbtla.locator("span").first.inner_text(), "BTBtla 0")
        text_content = btbtla.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("BTBtla：暂无结果", text_content)
        btbtla.focus()
        self.assertIn("BTBtla：没有匹配项", page.locator(".discovery-resource-site-details.is-visible").inner_text())
        disabled = page.locator(".discovery-resource-site-status.is-disabled")
        self.assertEqual(disabled.count(), 1)
        text_content = disabled.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("Nyaa：未启用", text_content)

    def test_filter_select_focus_stays_inside_complete_wrapper_without_geometry_shift(self):
        page = self.open_filter_controls()
        wrapper = page.locator(".discovery-filter-control").first
        select = wrapper.locator("select")

        def focus_metrics(*, focused=False):
            # 等当前焦点和 CSS 过渡稳定后，在同一次浏览器求值中取得快照；
            # 分开等待阴影再读取，可能跨过原生 select 的焦点/动画切换。
            snapshot = page.wait_for_function("""focused => {
                const wrapper = document.querySelector('.discovery-filter-control');
                const select = wrapper.querySelector('select');
                const rect = wrapper.getBoundingClientRect();
                const style = getComputedStyle(wrapper);
                const region = wrapper.parentElement.getBoundingClientRect();
                const ring = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
                const selectStyle = getComputedStyle(select);
                if (focused && (document.activeElement !== select
                    || !wrapper.matches(':focus-within')
                    || wrapper.getAnimations().some(animation =>
                        animation.pending || animation.playState === 'running'))) return false;
                return {
                    rect: [rect.x, rect.y, rect.width, rect.height],
                    focusWithin: wrapper.matches(':focus-within'),
                    focusVisible: select.matches(':focus-visible'),
                    active: document.activeElement === select,
                    wrapperShadow: style.boxShadow,
                    wrapperBorders: [style.borderTopColor, style.borderRightColor, style.borderBottomColor, style.borderLeftColor],
                    wrapperOutline: style.outlineStyle,
                    outlineFits: rect.top - ring >= region.top && rect.bottom + ring <= region.bottom
                        && rect.left - ring >= region.left && rect.right + ring <= region.right,
                    selectOutline: selectStyle.outlineStyle,
                    selectShadow: selectStyle.boxShadow,
                };
            }""", arg=focused)
            try:
                return snapshot.json_value()
            finally:
                snapshot.dispose()

        initial = focus_metrics()
        select.click()
        page.keyboard.press("Escape")
        clicked = focus_metrics(focused=True)
        self.assertTrue(clicked["focusWithin"])
        self.assertEqual(clicked["wrapperShadow"], "none")
        self.assertEqual(len(set(clicked["wrapperBorders"])), 1)
        self.assertEqual(clicked["wrapperBorders"], initial["wrapperBorders"])
        self.assertEqual(clicked["selectOutline"], "none")
        self.assertEqual(clicked["selectShadow"], "none")
        self.assertEqual(clicked["rect"], initial["rect"])

        page.evaluate("document.activeElement.blur()")
        page.locator("#discovery-search-submit").focus()
        page.keyboard.press("Tab")
        keyboard = focus_metrics(focused=True)
        self.assertTrue(keyboard["focusWithin"])
        self.assertTrue(keyboard["active"])
        self.assertTrue(keyboard["focusVisible"])
        self.assertEqual(keyboard["wrapperOutline"], "solid")
        self.assertTrue(keyboard["outlineFits"])
        self.assertEqual(keyboard["wrapperShadow"], "none")
        self.assertEqual(keyboard["wrapperBorders"], initial["wrapperBorders"])
        self.assertEqual(len(set(keyboard["wrapperBorders"])), 1)
        self.assertEqual(keyboard["selectOutline"], "none")
        self.assertEqual(keyboard["selectShadow"], "none")
        self.assertEqual(keyboard["rect"], initial["rect"])


    def open_catalogue(self, *, width=1440, theme="light", cards=None, details=None, requests=None,
                       search_response=None, watchlist_requests=None):
        from jinja2 import Environment, FileSystemLoader
        templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
        html = templates.get_template("discovery.html").render(
            active="discovery", resource_results_enabled=details is None, douban_enabled=True,
            csrf_token=lambda: "test",
            url_for=lambda name: "/" + name.split(".")[-1],
            static_url=lambda path: "/static/" + path,
        )
        html = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", html)
        context = self.browser.new_context(viewport={"width": width, "height": 850}, reduced_motion="reduce")
        self.addCleanup(context.close)
        if search_response is not None:
            context.add_init_script("window.IntersectionObserver = undefined")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        cards = cards if cards is not None else [
            {"provider": "douban", "media_type": "tv", "external_id": "1", "title": "豆瓣剧集", "year": "2024"},
            {"provider": "bangumi", "media_type": "tv", "external_id": "2", "title": "番组周历", "year": "2025", "release_date": "2025-10-01", "weekday": 1},
            {"provider": "tmdb", "media_type": "movie", "external_id": "3", "title": "TMDB电影", "year": "2023", "release_date": "2023-07-21"},
        ]
        def route_request(route):
            path = route.request.url.split("mediaflux.test", 1)[-1]
            if path.startswith("/api/"):
                if requests is not None:
                    requests.append(path)
                if path.startswith("/api/discovery/search?") and search_response is not None:
                    payload = search_response(parse_qs(urlsplit(path).query))
                elif path.startswith("/api/discovery/watchlist"):
                    if watchlist_requests is not None:
                        watchlist_requests.append((route.request.method, path))
                    payload = {"success": True}
                elif path.startswith("/api/discovery/detail/"):
                    payload = details or {}
                elif path.startswith("/api/discovery/items?"):
                    payload = {"items": cards, "has_more": False}
                elif path.startswith("/api/discovery/filters/"):
                    payload = {"filters": []}
                else:
                    payload = {"sections": [{"key": f"s{index}", "title": f"栏目 {index}", "items": cards} for index in range(6)]}
                route.fulfill(json=payload)
            elif path == "/static/css/main.css":
                route.fulfill(body=self.styles, content_type="text/css")
            elif path.startswith("/static/"):
                route.fulfill(status=204)
            else:
                route.fulfill(body=html, content_type="text/html")
        context.route("**/*", route_request)
        page.goto("http://mediaflux.test/discovery", wait_until="domcontentloaded")
        page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
        page.add_script_tag(path=str(ROOT / "app/static/js/lucide.min.js"))
        page.evaluate("window.renderLucideIcons = () => lucide.createIcons()")
        page.add_script_tag(content=self.script)
        page.locator(".discovery-card:not(.discovery-skeleton)").first.wait_for()
        self.assertEqual(errors, [])
        return page, errors

    @staticmethod
    def search_payload(*, items=(), failed=(), has_more=False) -> dict[str, Any]:
        providers = ("tmdb", "douban", "bangumi")
        return {
            "items": list(items), "has_more": has_more,
            "providers_attempted": list(providers),
            "providers_succeeded": [name for name in providers if name not in failed],
            "errors": [{"provider": name, "code": "unavailable", "message": "数据源暂不可用", "retry_after": 0}
                       for name in failed],
        }

    @staticmethod
    def submit_catalogue_search(page):
        page.locator("#discovery-search-query").fill("状态测试")
        page.locator("#discovery-search-form").evaluate("form => form.requestSubmit()")
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")

    @staticmethod
    def catalogue_page(number, genre="all"):
        return {"items": [{"provider": "tmdb", "media_type": "movie", "external_id": f"{genre}-{number}",
                           "title": f"{genre} 第{number}页"}], "has_more": number < 3}

    def open_paged_catalogue(self, *, width, search=False):
        from app.discovery.registry import list_filter_definitions

        calls = []

        def search_response(params):
            number = int(params["page"][0])
            calls.append(("search", number, params["providers"][0]))
            payload = self.catalogue_page(number)
            return self.search_payload(items=payload["items"], has_more=payload["has_more"])

        page, errors = self.open_catalogue(width=width, search_response=search_response)

        def filters(route):
            provider, media_type = urlsplit(route.request.url).path.rsplit("/", 2)[-2:]
            route.fulfill(json=list_filter_definitions(provider, media_type))

        def items(route):
            params = parse_qs(urlsplit(route.request.url).query)
            number, genre = int(params["page"][0]), params.get("with_genres", ["all"])[0]
            calls.append((params["provider"][0], number, genre))
            route.fulfill(json=self.catalogue_page(number, genre))

        page.route("**/api/discovery/filters/**", filters)
        page.route("**/api/discovery/items?**", items)
        if search:
            self.submit_catalogue_search(page)
        else:
            page.locator("#discovery-tab-tmdb-movie").click()
            page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        page.locator("#discovery-load-more").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                         ["all 第1页", "all 第2页"])
        return page, errors, calls

    @staticmethod
    def hold_catalogue_request(page, *, search=False, ignore_abort=False, payload=None, status=200):
        page.evaluate("""({search, ignoreAbort, payload, status}) => {
            const original = window.fetch;
            window.catalogueAborted = false;
            window.heldCatalogueQuery = null;
            window.fetch = (url, options = {}) => {
                const parsed = new URL(String(url), location.href);
                if (window.heldCatalogueQuery || parsed.pathname !== (search ? '/api/discovery/search' : '/api/discovery/items')
                    || (!search && parsed.searchParams.get('provider') !== 'tmdb')) return original(url, options);
                window.heldCatalogueQuery = Object.fromEntries(parsed.searchParams);
                return new Promise((resolve, reject) => {
                    window.releaseCataloguePage = () => {
                        resolve(new Response(JSON.stringify(payload), {status, headers: {'Content-Type': 'application/json'}}));
                        window.catalogueReturned = true;
                    };
                    options.signal.addEventListener('abort', () => {
                        window.catalogueAborted = true;
                        if (!ignoreAbort) reject(new DOMException('cancelled catalogue request', 'AbortError'));
                    }, {once: true});
                });
            };
        }""", {"search": search, "ignoreAbort": ignore_abort, "payload": payload, "status": status})

    def test_cancelled_standard_filter_keeps_committed_cache_and_late_results_out(self):
        for width in (1440, 390):
            for ignore_abort in (False, True):
                with self.subTest(width=width, ignore_abort=ignore_abort):
                    page, errors, calls = self.open_paged_catalogue(width=width)
                    self.hold_catalogue_request(page, ignore_abort=ignore_abort, payload=self.catalogue_page(1, "28"))
                    page.locator("select[data-filter-key='with_genres']").select_option("28")
                    page.wait_for_function("window.heldCatalogueQuery !== null")
                    self.assertEqual(page.evaluate("window.heldCatalogueQuery.with_genres"), "28")
                    self.assertEqual(page.evaluate("window.heldCatalogueQuery.page"), "1")
                    page.locator("#discovery-tab-douban-tv").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    before_restore = list(calls)
                    page.locator("#discovery-tab-tmdb-movie").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertTrue(page.evaluate("window.catalogueAborted"))
                    self.assertEqual(calls, before_restore, "新鲜的已提交缓存应直接恢复")
                    self.assertEqual(page.locator("select[data-filter-key='with_genres']").input_value(), "")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页"])
                    self.assertTrue(page.locator("#discovery-load-more-row").is_visible())
                    page.locator("#discovery-load-more").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(calls[-1], ("tmdb", 3, "all"))
                    page.evaluate("window.releaseCataloguePage()")
                    page.wait_for_function("window.catalogueReturned === true")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页", "all 第3页"])
                    self.assertEqual(page.locator("select[data-filter-key='with_genres']").input_value(), "")
                    self.assertTrue(page.locator("#discovery-load-more-row").is_hidden())
                    self.assertEqual(errors, [])
                    page.close()

    def test_standard_filter_commits_only_success_and_reuses_matching_cache(self):
        for width in (1440, 390):
            for success in (True, False):
                with self.subTest(width=width, success=success):
                    page, errors, calls = self.open_paged_catalogue(width=width)
                    page.evaluate("window.committedCards = [...document.querySelectorAll('#discovery-grid .discovery-card')]")
                    sizes = page.locator(".discovery-toolbar, #discovery-grid, #discovery-load-more").evaluate_all(
                        "nodes => nodes.map(node => {const box = node.getBoundingClientRect(); return [box.width, box.height]})")
                    self.hold_catalogue_request(page, payload=self.catalogue_page(1, "28") if success else {"detail": "筛选暂不可用"},
                                                status=200 if success else 503)
                    page.locator("select[data-filter-key='with_genres']").select_option("28")
                    page.wait_for_function("window.heldCatalogueQuery !== null")
                    page.wait_for_timeout(350)
                    self.assertTrue(page.evaluate("window.committedCards.every(card => card.isConnected)"))
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页"])
                    self.assertTrue(page.locator("#discovery-load-more-row").is_visible())
                    self.assertEqual(page.locator(".discovery-toolbar, #discovery-grid, #discovery-load-more").evaluate_all(
                        "nodes => nodes.map(node => {const box = node.getBoundingClientRect(); return [box.width, box.height]})"), sizes)
                    self.assertEqual(page.locator(".discovery-skeleton").count(), 0)
                    page.evaluate("window.releaseCataloguePage()")
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(page.locator("select[data-filter-key='with_genres']").input_value(), "28" if success else "")
                    if not success:
                        self.assertIn("筛选暂不可用", page.locator("#discovery-live").inner_text())
                        self.assertTrue(page.evaluate("window.committedCards.every(card => card.isConnected)"))
                    page.locator("#discovery-load-more").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(calls[-1], ("tmdb", 2, "28") if success else ("tmdb", 3, "all"))
                    if success:
                        count = len(calls)
                        page.locator("select[data-filter-key='with_genres']").select_option("")
                        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                         ["all 第1页", "all 第2页"])
                        page.locator("select[data-filter-key='with_genres']").select_option("28")
                        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                         ["28 第1页", "28 第2页"])
                        self.assertEqual(len(calls), count, "条件各自命中的新鲜缓存无需重新请求")
                        page.evaluate("() => {const original = Date.now; Date.now = () => original() + 121000}")
                        page.locator("select[data-filter-key='with_genres']").select_option("")
                        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                        self.assertEqual(calls[-1], ("tmdb", 1, "all"))
                        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(), ["all 第1页"])
                    else:
                        page.locator("#discovery-tab-douban-tv").click()
                        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                        page.locator("#discovery-tab-tmdb-movie").click()
                        self.assertEqual(page.locator("select[data-filter-key='with_genres']").input_value(), "")
                        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                         ["all 第1页", "all 第2页", "all 第3页"])
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    self.assertEqual(errors, [])
                    page.close()

    def test_expired_multipage_cache_rebuilds_from_first_page(self):
        for width in (1440, 390):
            for search in (False, True):
                with self.subTest(width=width, search=search):
                    page, errors, calls = self.open_paged_catalogue(width=width, search=search)
                    page.locator("#discovery-tab-douban-tv").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    page.evaluate("() => {const original = Date.now; Date.now = () => original() + 121000}")
                    payload = self.catalogue_page(1)
                    if search:
                        payload = self.search_payload(items=payload["items"], has_more=True)
                    self.hold_catalogue_request(page, search=search, payload=payload)
                    if search:
                        page.locator("#discovery-search-form").evaluate("form => form.requestSubmit()")
                    else:
                        page.locator("#discovery-tab-tmdb-movie").click()
                    page.wait_for_function("window.heldCatalogueQuery !== null")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页"])
                    self.assertEqual(page.evaluate("window.heldCatalogueQuery.page"), "1", "过期累计列表必须从首页重建")
                    page.evaluate("window.releaseCataloguePage()")
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(), ["all 第1页"])
                    page.locator("#discovery-load-more").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(calls[-1][1], 2)
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页"])
                    self.assertEqual(errors, [])
                    page.close()

    def test_expired_cache_failure_or_cancel_preserves_committed_pages(self):
        for width, search in ((1440, False), (390, True)):
            for outcome in ("failure", "cancel", "late"):
                with self.subTest(width=width, search=search, outcome=outcome):
                    page, errors, calls = self.open_paged_catalogue(width=width, search=search)
                    page.locator("#discovery-tab-douban-tv").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    page.evaluate("() => {const original = Date.now; Date.now = () => original() + 121000}")
                    payload = self.catalogue_page(1)
                    if search:
                        payload = self.search_payload(items=payload["items"], has_more=True)
                    self.hold_catalogue_request(page, search=search, ignore_abort=outcome == "late",
                                                payload={"detail": "刷新暂不可用"} if outcome == "failure" else payload,
                                                status=503 if outcome == "failure" else 200)
                    if search:
                        page.locator("#discovery-search-form").evaluate("form => form.requestSubmit()")
                    else:
                        page.locator("#discovery-tab-tmdb-movie").click()
                    page.wait_for_function("window.heldCatalogueQuery !== null")
                    self.assertEqual(page.evaluate("window.heldCatalogueQuery.page"), "1")
                    if outcome == "failure":
                        page.evaluate("window.releaseCataloguePage()")
                        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                        self.assertIn("刷新暂不可用", page.locator("#discovery-live").inner_text())
                    else:
                        page.locator("#discovery-tab-douban-tv").click()
                        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                        self.assertTrue(page.evaluate("window.catalogueAborted"))
                        count = len(calls)
                        if search:
                            self.submit_catalogue_search(page)
                        else:
                            page.locator("#discovery-tab-tmdb-movie").click()
                        self.assertEqual(len(calls), count, "取消的首页刷新不能污染可直接恢复的累计缓存")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页"])
                    page.locator("#discovery-load-more").click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                    self.assertEqual(calls[-1][1], 3, "失败或取消不能提交首页页码")
                    page.evaluate("window.releaseCataloguePage()")
                    page.wait_for_function("window.catalogueReturned === true")
                    self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                     ["all 第1页", "all 第2页", "all 第3页"])
                    self.assertTrue(page.locator("#discovery-load-more-row").is_hidden())
                    self.assertEqual(errors, [])
                    page.close()

    def test_expired_partial_search_rebuilds_all_sources_from_page_one(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                calls = []
                responses = [
                    self.search_payload(items=self.catalogue_page(1)["items"], has_more=True),
                    self.search_payload(items=self.catalogue_page(2)["items"], failed=("tmdb",)),
                    self.search_payload(items=self.catalogue_page(1)["items"], has_more=True),
                    self.search_payload(items=self.catalogue_page(2)["items"]),
                ]

                def respond(params):
                    calls.append((int(params["page"][0]), params["providers"][0]))
                    return responses[len(calls) - 1]

                page, errors = self.open_catalogue(width=width, search_response=respond)
                self.submit_catalogue_search(page)
                page.locator("#discovery-load-more").click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertIn("重试当前页", page.locator("#discovery-load-more").inner_text())
                page.locator("#discovery-tab-douban-tv").click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                page.evaluate("() => {const original = Date.now; Date.now = () => original() + 121000}")
                self.submit_catalogue_search(page)
                self.assertEqual(calls[-1], (1, "tmdb,douban,bangumi"))
                self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(), ["all 第1页"])
                self.assertNotIn("重试", page.locator("#discovery-load-more").inner_text())
                page.locator("#discovery-load-more").click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertEqual(calls, [(1, "tmdb,douban,bangumi"), (2, "tmdb,douban,bangumi"),
                                         (1, "tmdb,douban,bangumi"), (2, "tmdb,douban,bangumi")])
                self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(),
                                 ["all 第1页", "all 第2页"])
                self.assertEqual(errors, [])
                page.close()

    def test_search_saved_card_first_click_removes_watchlist(self):
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                "title": "已收藏电影", "state": "watchlisted"}
        mutations = []
        page, errors = self.open_catalogue(
            search_response=lambda _params: self.search_payload(items=[card]),
            watchlist_requests=mutations,
        )
        self.submit_catalogue_search(page)
        button = page.locator('#discovery-grid [data-watchlist-key="tmdb:movie:550"]')
        self.assertEqual(button.get_attribute("aria-pressed"), "true")
        button.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已移出')")
        self.assertEqual(mutations, [("DELETE", "/api/discovery/watchlist/tmdb/movie/550")])
        self.assertEqual(button.get_attribute("aria-pressed"), "false")
        self.assertEqual(errors, [])

    def test_stale_douban_watchlist_button_retries_only_after_user_clicks_corrected_identity(self):
        card = {"provider": "douban", "media_type": "movie", "external_id": "25754848",
                "title": "琅琊榜", "state": "watchlisted"}
        page, errors = self.open_catalogue(width=390, search_response=lambda _: self.search_payload(items=[card]))
        mutations = []

        def mutate(route):
            path = urlsplit(route.request.url).path
            mutations.append((route.request.method, path))
            if path.endswith("/movie/25754848"):
                route.fulfill(status=409, json={
                    "code": "watchlist_identity_changed", "error": "请核对剧集收藏",
                    "current": {"provider": "douban", "media_type": "tv", "external_id": "25754848",
                                "stable_id": "douban:tv:25754848", "in_watchlist": True},
                })
            else:
                route.fulfill(json={"success": True, "removed": True})

        page.route("**/api/discovery/watchlist/**", mutate)
        page.evaluate("window.appAlert = () => {}")
        self.submit_catalogue_search(page)
        page.locator('#discovery-grid [data-watchlist-key="douban:movie:25754848"]').click()
        button = page.locator('#discovery-grid [data-watchlist-key="douban:tv:25754848"]')
        button.wait_for()
        self.assertEqual(button.get_attribute("aria-pressed"), "true")
        self.assertIn("请核对剧集收藏", page.locator("#discovery-live").inner_text())
        self.assertEqual(mutations, [("DELETE", "/api/discovery/watchlist/douban/movie/25754848")])
        button.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已移出')")
        self.assertEqual(button.get_attribute("aria-pressed"), "false")
        self.assertEqual(mutations[-1], ("DELETE", "/api/discovery/watchlist/douban/tv/25754848"))
        self.assertEqual(len(mutations), 2)
        self.assertEqual(errors, [])

    def test_watchlist_updates_all_matching_cards_without_replacing_nodes(self):
        for width in (390, 1440):
            with self.subTest(width=width):
                card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                        "title": "同一作品", "state": "none"}
                cards = [card, {**card, "media_type": "tv"}, {**card, "provider": "douban"}]
                mutations = []
                page, errors = self.open_catalogue(width=width, cards=cards, watchlist_requests=mutations)
                matches = page.locator('[data-watchlist-key="tmdb:movie:550"]')
                self.assertEqual(matches.count(), 6)
                page.evaluate("window.originalCards = [...document.querySelectorAll('.discovery-card')]")
                for active, method in ((True, "POST"), (False, "DELETE")):
                    matches.nth(0 if active else 1).click()
                    page.wait_for_function("!document.querySelector('.discovery-watchlist-action.is-pending')")
                    self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"),
                                     [str(active).lower()] * 6)
                    self.assertEqual(page.locator('.discovery-card.is-watchlisted').count(), 6 if active else 0)
                    self.assertEqual(mutations[-1][0], method)
                    self.assertTrue(page.evaluate("window.originalCards.every(card => card.isConnected)"))
                for key in ("tmdb:tv:550", "douban:movie:550"):
                    self.assertEqual(page.locator(f'[data-watchlist-key="{key}"][aria-pressed="true"]').count(), 0)
                self.assertEqual([method for method, _path in mutations], ["POST", "DELETE"])
                self.assertEqual(errors, [])

    def test_watchlist_serializes_same_identity_across_cards_and_tabs(self):
        for width in (390, 1440):
            with self.subTest(width=width):
                card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                        "title": "同一作品", "state": "none"}
                cards = [card, {**card, "media_type": "tv"}, {**card, "provider": "douban"}]
                page, errors = self.open_catalogue(width=width, cards=cards)
                # 服务端已提交第一个 POST，仅延迟回执；其它同身份入口不得再发写请求。
                page.evaluate("""() => {
                    const originalFetch = window.fetch;
                    window.watchlistMethods = [];
                    window.watchlistSaved = false;
                    window.fetch = (url, options = {}) => {
                        if (!String(url).startsWith('/api/discovery/watchlist')) return originalFetch(url, options);
                        window.watchlistMethods.push(options.method);
                        window.watchlistSaved = options.method === 'POST';
                        const response = () => new Response(JSON.stringify({success: true}), {
                            headers: {'Content-Type': 'application/json'},
                        });
                        if (window.watchlistMethods.length === 1) {
                            return new Promise(resolve => { window.finishWatchlist = () => resolve(response()); });
                        }
                        return Promise.resolve(response());
                    };
                }""")
                matches = page.locator('[data-watchlist-key="tmdb:movie:550"]')
                first = matches.first
                first.scroll_into_view_if_needed()
                # 卡片原有 hover 会整体上移；核对卡内位置和尺寸以检查 pending 引发的跳位。
                geometry = """button => {
                    const card = button.closest('.discovery-card').getBoundingClientRect();
                    return [button, button.querySelector('svg')].map(node => {
                        const {x, y, width, height} = node.getBoundingClientRect();
                        return {x: x - card.x, y: y - card.y, width, height};
                    });
                }"""
                before = first.evaluate(geometry)
                first.evaluate("button => window.originalWatchlistIcon = button.querySelector('svg')")
                first.click()
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.disabled)"), [True] * 6)
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.classList.contains('is-pending'))"), [True] * 6)
                self.assertEqual(first.evaluate(geometry), before)
                self.assertTrue(first.evaluate("button => button.querySelector('svg') === window.originalWatchlistIcon"))
                for key in ("tmdb:tv:550", "douban:movie:550"):
                    self.assertTrue(page.locator(f'[data-watchlist-key="{key}"]').first.is_enabled())
                matches.nth(1).evaluate("button => button.click()")

                page.locator('#discovery-tab-tmdb-movie').click()
                current = page.locator('#discovery-grid [data-watchlist-key="tmdb:movie:550"]')
                current.wait_for()
                self.assertTrue(current.is_disabled(), "切 Tab 新建的同身份卡必须继承在途状态")
                current_classes = current.get_attribute("class")
                assert current_classes is not None
                self.assertIn("is-pending", current_classes)
                current.evaluate("button => button.click()")
                page.locator('#discovery-tab-sections').click()
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.disabled)"), [True] * 6)
                matches.nth(1).evaluate("button => button.click()")
                self.assertEqual(page.evaluate("window.watchlistMethods"), ["POST"])

                first.scroll_into_view_if_needed()
                before = first.evaluate(geometry)
                page.evaluate("window.finishWatchlist()")
                page.wait_for_function("!document.querySelector('.discovery-watchlist-action.is-pending')")
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.disabled)"), [False] * 6)
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["true"] * 6)
                self.assertEqual(first.evaluate(geometry), before)
                matches.nth(1).click()
                page.wait_for_function("!document.querySelector('.discovery-watchlist-action.is-pending')")
                self.assertEqual(page.evaluate("window.watchlistMethods"), ["POST", "DELETE"])
                self.assertFalse(page.evaluate("window.watchlistSaved"))
                page.locator('#discovery-tab-tmdb-movie').click()
                self.assertTrue(current.is_enabled())
                self.assertEqual(current.get_attribute("aria-pressed"), "false")
                page.locator('#discovery-tab-sections').click()
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["false"] * 6)
                self.assertEqual(errors, [])

    def test_watchlist_updates_cached_views_and_preserves_subscription_state(self):
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                "title": "已订阅电影", "state": "subscribed", "in_watchlist": True, "watchlisted": True}
        mutations, requests = [], []
        page, errors = self.open_catalogue(cards=[card], requests=requests, watchlist_requests=mutations)
        # 保留实际 response.json 交给产品的对象引用，验证订阅字段而不导出产品内部状态。
        page.evaluate("""() => {
            const originalFetch = window.fetch;
            window.catalogueItems = [];
            window.fetch = async (...args) => {
                const response = await originalFetch(...args);
                if (String(args[0]).startsWith('/api/discovery/items?')) {
                    const parse = response.json.bind(response);
                    response.json = async () => {
                        const payload = await parse();
                        window.catalogueItems = payload.items;
                        return payload;
                    };
                }
                return response;
            };
        }""")
        page.locator('#discovery-tab-tmdb-movie').click()
        button = page.locator('#discovery-grid [data-watchlist-key="tmdb:movie:550"]')
        button.wait_for()
        reads = len(requests)
        button.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已移出')")
        self.assertEqual(page.evaluate("catalogueItems.map(({state, in_watchlist, watchlisted}) => ({state, in_watchlist, watchlisted}))"),
                         [{"state": "subscribed", "in_watchlist": False, "watchlisted": False}])
        page.locator('#discovery-tab-sections').click()
        matches = page.locator('[data-watchlist-key="tmdb:movie:550"]')
        self.assertEqual(matches.count(), 6)
        self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["false"] * 6)
        matches.first.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已收藏')")
        page.locator('#discovery-tab-tmdb-movie').click()
        self.assertEqual(button.get_attribute("aria-pressed"), "true")
        self.assertEqual(len(requests), reads + 2, "切换命中新鲜快照，不应靠额外请求修正收藏")
        self.assertEqual(page.evaluate("catalogueItems[0].state"), "subscribed")
        self.assertEqual([method for method, _path in mutations], ["DELETE", "POST"])
        self.assertEqual(errors, [])

    def test_watchlist_failure_after_tab_switch_keeps_old_values_and_allows_retry(self):
        for active, failure in ((False, "http"), (True, "network")):
            with self.subTest(active=active, failure=failure):
                card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                        "title": "收藏重试", "state": "watchlisted" if active else "none"}
                mutations, pending = [], []
                page, errors = self.open_catalogue(cards=[card], watchlist_requests=mutations)
                page.evaluate("window.appAlert = () => {}")
                page.route("**/api/discovery/watchlist**", lambda route: pending.append(route))
                matches = page.locator('[data-watchlist-key="tmdb:movie:550"]')
                matches.first.click()
                self.assertEqual(len(pending), 1)
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.disabled)"), [True] * 6)
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"),
                                 [str(active).lower()] * 6)
                page.locator('#discovery-tab-tmdb-movie').click()
                button = page.locator('#discovery-grid [data-watchlist-key="tmdb:movie:550"]')
                button.wait_for()
                self.assertTrue(button.is_disabled())
                page.evaluate("document.getElementById('discovery-live').textContent = ''")
                if failure == "http":
                    pending.pop().fulfill(status=503, json={"error": "收藏暂不可用"})
                else:
                    pending.pop().abort("failed")
                page.wait_for_function("document.getElementById('discovery-live').textContent.length > 0")
                self.assertTrue(button.is_enabled())
                button_classes = button.get_attribute("class")
                assert button_classes is not None
                self.assertNotIn("is-pending", button_classes)
                self.assertEqual(button.get_attribute("aria-pressed"), str(active).lower())
                self.assertNotIn("已收藏", page.locator('#discovery-live').inner_text())
                self.assertNotIn("已移出", page.locator('#discovery-live').inner_text())
                page.locator('#discovery-tab-sections').click()
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"),
                                 [str(active).lower()] * 6)
                self.assertTrue(matches.first.is_enabled())
                page.unroute("**/api/discovery/watchlist**")
                matches.first.click()
                page.wait_for_function("!document.querySelector('.discovery-watchlist-action.is-pending')")
                self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"),
                                 [str(not active).lower()] * 6)
                self.assertEqual([method for method, _path in mutations], ["DELETE" if active else "POST"])
                self.assertEqual(errors, [])

    def test_watchlist_late_success_updates_current_view_and_saved_sections(self):
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                "title": "迟到的收藏回执", "state": "none"}
        pending = []
        page, errors = self.open_catalogue(cards=[card])
        page.route("**/api/discovery/watchlist**", lambda route: pending.append(route))
        page.locator('[data-watchlist-key="tmdb:movie:550"]').first.click()
        self.assertEqual(len(pending), 1)
        page.locator('#discovery-tab-tmdb-movie').click()
        button = page.locator('#discovery-grid [data-watchlist-key="tmdb:movie:550"]')
        button.wait_for()
        self.assertEqual(button.get_attribute("aria-pressed"), "false")
        pending.pop().fulfill(json={"success": True})
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已收藏')")
        self.assertEqual(button.get_attribute("aria-pressed"), "true")
        page.locator('#discovery-tab-sections').click()
        self.assertEqual(page.locator('[data-watchlist-key="tmdb:movie:550"]').evaluate_all(
            "buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["true"] * 6)
        self.assertEqual(errors, [])

    def test_watchlist_explicit_false_is_not_overridden_by_legacy_flags(self):
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                "title": "旧快照", "state": "watchlisted", "watchlisted": True, "in_watchlist": False}
        mutations = []
        page, errors = self.open_catalogue(cards=[card], watchlist_requests=mutations)
        buttons = page.locator('[data-watchlist-key="tmdb:movie:550"]')
        self.assertEqual(buttons.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["false"] * 6)
        buttons.first.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已收藏')")
        self.assertEqual([method for method, _path in mutations], ["POST"])
        self.assertEqual(errors, [])

    def test_legacy_douban_watchlist_detail_uses_the_verified_series_for_mapping(self):
        card = {"provider": "douban", "media_type": "movie", "external_id": "25754848", "title": "琅琊榜",
                "state": "watchlisted", "mapped_tmdb_id": "19"}
        detail = {"provider": "douban", "media_type": "tv", "external_id": "25754848", "title": "琅琊榜",
                  "state": "watchlisted", "tmdb_id": ""}
        requests = []
        page, errors = self.open_catalogue(width=390, cards=[card], details=detail)

        def mapping(route):
            requests.append(route.request.post_data_json)
            route.fulfill(json={"candidates": []})

        page.route("**/api/discovery/map", mapping)
        page.locator(".discovery-card-open").first.click()
        page.locator(".discovery-detail-fields").wait_for()
        self.assertIn("剧集", page.locator(".discovery-detail-source").inner_text())
        self.assertEqual([(body["external_id"], body["media_type"]) for body in requests], [("25754848", "tv")])
        self.assertEqual(errors, [])

    def test_watchlist_detail_entry_keeps_cards_and_subscription_list_intact(self):
        from jinja2 import Environment, FileSystemLoader
        from app.modules.rss_subscription_config import RSS_SUBSCRIPTION_DEFAULTS

        card = {"provider": "tmdb", "media_type": "movie", "external_id": "550",
                "title": "已订阅电影", "state": "watchlisted", "tmdb_id": "550"}
        requests, mutations = [], []
        page, errors = self.open_catalogue(width=390, cards=[card], details=card,
                                           requests=requests, watchlist_requests=mutations)
        page.locator('.discovery-card-open').first.click()
        page.locator('.discovery-detail-fields').wait_for()
        page.keyboard.press("Escape")
        page.locator('#discovery-detail-dialog').wait_for(state="hidden")
        matches = page.locator('[data-watchlist-key="tmdb:movie:550"]')
        self.assertEqual(matches.evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-pressed'))"), ["true"] * 6)
        matches.first.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已移出')")
        matches.last.click()
        page.wait_for_function("document.getElementById('discovery-live').textContent.includes('已收藏')")

        templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
        html = templates.get_template("rss.html").render(
            active="rss", discovery_enabled=True, resource_results_enabled=False,
            rss_subscription_defaults=RSS_SUBSCRIPTION_DEFAULTS,
            rss_inherited_dir_id="0", rss_inherited_dir_name="根目录",
            csrf_token=lambda: "test", url_for=lambda name: "/" + name.split(".")[-1],
            static_url=lambda path: "/static/" + path,
        )
        html = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", html)
        row = {**card, "subscription": {"id": 7, "enabled": True, "status": "active"}}
        page.route("**/rss", lambda route: route.fulfill(body=html, content_type="text/html"))

        def subscription_reply(route):
            requests.append(route.request.url)
            if route.request.method == "DELETE":
                mutations.append(("DELETE", urlsplit(route.request.url).path))
                route.fulfill(json={"success": True, "removed": True})
                return
            rows = [row] if mutations[-1][0] == "POST" else []
            payload = ({"items": rows, "total": len(rows), "has_more": False, "next": None}
                       if urlsplit(route.request.url).path.endswith("/watchlist") else {})
            route.fulfill(json=payload)

        page.route("**/api/subscriptions/**", subscription_reply)
        page.goto("http://mediaflux.test/rss#watchlist", wait_until="domcontentloaded")
        page.evaluate("window.renderLucideIcons = () => {}; window.appConfirm = async () => true; window.appAlert = () => {}")
        page.add_script_tag(content=self.script)
        page.add_script_tag(path=str(ROOT / "app/static/js/subscriptions.js"))
        saved = page.locator('.subscription-watch-card')
        saved.wait_for()
        self.assertIn("已订阅", saved.inner_text())
        saved.locator('a[data-media-profile-link]').first.click()
        page.locator('.discovery-detail-fields').wait_for()
        self.assertEqual(urlsplit(page.url).path, "/rss")
        self.assertEqual(urlsplit(page.url).fragment, "watchlist")
        page.keyboard.press("Escape")
        page.locator('#discovery-detail-dialog').wait_for(state="hidden")
        self.assertIn("已订阅", saved.inner_text())
        self.assertEqual([method for method, _path in mutations], ["DELETE", "POST"])
        saved.locator('[data-watch-action="remove"]').click()
        saved.wait_for(state="detached")
        self.assertEqual([method for method, _path in mutations], ["DELETE", "POST", "DELETE"])
        self.assertFalse(any("/api/subscriptions/media/7" in path for path in requests))
        self.assertEqual(errors, [])

    def test_search_all_sources_failed_retries_first_page(self):
        calls = []
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "恢复结果"}

        def respond(params):
            calls.append(int(params["page"][0]))
            return self.search_payload(failed=("tmdb", "douban", "bangumi")) if len(calls) == 1 else self.search_payload(items=[card])

        page, errors = self.open_catalogue(search_response=respond)
        self.submit_catalogue_search(page)
        self.assertEqual(page.locator(".discovery-state-error").count(), 1)
        self.assertEqual(page.locator(".discovery-state-empty").count(), 0)
        self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
        page.locator(".discovery-state-error button").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 1)
        self.assertEqual(page.locator(".discovery-state-error").count(), 0)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(errors, [])

    def test_search_append_failure_keeps_cards_and_retries_same_page(self):
        for width in (390, 1440):
            with self.subTest(width=width):
                calls = []
                first = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "第一页"}
                second = {**first, "external_id": "2", "title": "第二页"}

                def respond(params):
                    calls.append(int(params["page"][0]))
                    if len(calls) == 1:
                        return self.search_payload(items=[first], has_more=True)
                    if len(calls) == 2:
                        return self.search_payload(failed=("tmdb", "douban", "bangumi"))
                    return self.search_payload(items=[first, second])

                page, errors = self.open_catalogue(width=width, search_response=respond)
                self.submit_catalogue_search(page)
                page.locator("#discovery-grid .discovery-card").evaluate("card => window.originalSearchCard = card")
                card_box = page.locator("#discovery-grid .discovery-card").bounding_box()
                page.evaluate("""() => {
                    window.searchSkeletonAdded = false;
                    new MutationObserver(records => {
                        window.searchSkeletonAdded ||= records.some(record => [...record.addedNodes].some(
                            node => node.nodeType === 1 && (node.matches('.discovery-skeleton') || node.querySelector('.discovery-skeleton'))));
                    }).observe(document.getElementById('discovery-grid'), {childList: true, subtree: true});
                }""")
                page.locator("#discovery-load-more").click()
                page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                self.assertTrue(page.locator("#discovery-load-more-row").is_visible())
                self.assertIn("重试", page.locator("#discovery-load-more").inner_text())
                self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
                self.assertTrue(page.evaluate("window.originalSearchCard === document.querySelector('#discovery-grid .discovery-card')"))
                self.assertEqual(page.locator("#discovery-grid .discovery-card").bounding_box(), card_box)
                self.assertFalse(page.evaluate("window.searchSkeletonAdded"))
                page.locator("#discovery-load-more").click()
                page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                self.assertEqual(calls, [1, 2, 2])
                self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 2)
                self.assertTrue(page.evaluate("window.originalSearchCard === document.querySelector('#discovery-grid .discovery-card')"))
                self.assertTrue(page.locator("#discovery-load-more-row").is_hidden())
                self.assertEqual(errors, [])

    def test_cancelled_append_or_refresh_keeps_cached_committed_page(self):
        for operation, width, ignore_abort in (("append", 390, False), ("append", 1440, True),
                                                ("refresh", 390, False), ("refresh", 1440, True)):
            with self.subTest(operation=operation, width=width, ignore_abort=ignore_abort):
                def payload(number):
                    return self.search_payload(items=[{
                        "provider": "tmdb", "media_type": "movie", "external_id": str(number),
                        "title": f"第{number}页",
                    }], has_more=number < 3)

                page, errors = self.open_catalogue(
                    width=width, search_response=lambda params: payload(int(params["page"][0])),
                )
                target = 2 if operation == "append" else 1
                page.evaluate("""({target, ignoreAbort, stalePayload}) => {
                    const originalFetch = window.fetch;
                    window.cataloguePages = [];
                    window.holdCataloguePage = false;
                    window.catalogueAborted = false;
                    window.fetch = (url, options = {}) => {
                        const parsed = new URL(String(url), location.href);
                        if (parsed.pathname !== '/api/discovery/search') return originalFetch(url, options);
                        const number = Number(parsed.searchParams.get('page'));
                        window.cataloguePages.push(number);
                        if (!window.holdCataloguePage || number !== target) return originalFetch(url, options);
                        window.holdCataloguePage = false;
                        return new Promise((resolve, reject) => {
                            window.releaseCataloguePage = () => {
                                resolve(new Response(JSON.stringify(stalePayload), {headers: {'Content-Type': 'application/json'}}));
                                window.catalogueLateReturned = true;
                            };
                            options.signal.addEventListener('abort', () => {
                                window.catalogueAborted = true;
                                if (!ignoreAbort) reject(new DOMException('mock cancelled page', 'AbortError'));
                            }, {once: true});
                        });
                    };
                }""", {"target": target, "ignoreAbort": ignore_abort, "stalePayload": payload(target)})
                self.submit_catalogue_search(page)
                if operation == "refresh":
                    page.locator('#discovery-load-more').click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                before = page.locator('#discovery-grid .discovery-card-title').all_text_contents()
                page.evaluate("""() => {
                    window.holdCataloguePage = true;
                    window.previousCatalogueCards = [...document.querySelectorAll('#discovery-grid .discovery-card')];
                }""")
                page.locator('#discovery-load-more' if operation == "append" else '#discovery-refresh').click()
                page.wait_for_function("typeof window.releaseCataloguePage === 'function'")
                self.assertTrue(page.evaluate("window.previousCatalogueCards.every(card => card.isConnected)"))
                page.locator('#discovery-tab-douban-tv').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertTrue(page.evaluate('window.catalogueAborted'))
                interrupted = page.evaluate('window.cataloguePages')
                self.submit_catalogue_search(page)
                self.assertEqual(page.evaluate('window.cataloguePages'), interrupted, "新鲜缓存恢复不能额外请求")
                self.assertEqual(page.locator('#discovery-grid .discovery-card-title').all_text_contents(), before)
                page.locator('#discovery-load-more').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                expected_pages = [1, 2, 2] if operation == "append" else [1, 2, 1, 3]
                self.assertEqual(page.evaluate('window.cataloguePages'), expected_pages)
                expected_titles = ['第1页', '第2页'] if operation == "append" else ['第1页', '第2页', '第3页']
                self.assertEqual(page.locator('#discovery-grid .discovery-card-title').all_text_contents(), expected_titles)
                page.evaluate('window.releaseCataloguePage()')
                page.wait_for_function('window.catalogueLateReturned === true')
                self.assertEqual(page.locator('#discovery-grid .discovery-card-title').all_text_contents(), expected_titles)
                self.assertEqual(errors, [])

    def test_cancelled_refresh_preserves_partial_provider_retry_in_cached_search(self):
        for partial_page in (1, 2):
            with self.subTest(partial_page=partial_page):
                calls = []
                all_providers = "tmdb,douban,bangumi"
                first = {"provider": "bangumi", "media_type": "tv", "external_id": "1", "title": "已有结果"}
                recovered = {"provider": "tmdb", "media_type": "movie", "external_id": "2", "title": "补齐结果"}

                def respond(params):
                    number, providers = int(params["page"][0]), params["providers"][0]
                    calls.append((number, providers))
                    if len(calls) == partial_page:
                        return self.search_payload(items=[first], failed=("tmdb",), has_more=True)
                    return self.search_payload(items=[recovered] if providers == "tmdb" else [first], has_more=True)

                page, errors = self.open_catalogue(search_response=respond)
                self.submit_catalogue_search(page)
                if partial_page == 2:
                    page.locator('#discovery-load-more').click()
                    page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertIn('重试当前页', page.locator('#discovery-load-more').inner_text())
                page.evaluate("""() => {
                    const originalFetch = window.fetch;
                    window.refreshRequest = null;
                    window.refreshAborted = false;
                    window.fetch = (url, options = {}) => {
                        const parsed = new URL(String(url), location.href);
                        if (parsed.pathname !== '/api/discovery/search' || window.refreshRequest) return originalFetch(url, options);
                        window.refreshRequest = Object.fromEntries(parsed.searchParams);
                        return new Promise((resolve, reject) => {
                            options.signal.addEventListener('abort', () => {
                                window.refreshAborted = true;
                                reject(new DOMException('mock cancelled refresh', 'AbortError'));
                            }, {once: true});
                        });
                    };
                }""")
                page.locator('#discovery-refresh').click()
                page.wait_for_function('window.refreshRequest !== null')
                refresh = page.evaluate('window.refreshRequest')
                self.assertEqual((refresh['page'], refresh['providers']), ('1', all_providers))
                page.locator('#discovery-tab-douban-tv').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertTrue(page.evaluate('window.refreshAborted'))
                self.submit_catalogue_search(page)
                self.assertEqual(len(calls), partial_page, "切回搜索应直接恢复快照")
                page.locator('#discovery-load-more').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertEqual(calls[-1], (partial_page, "tmdb"), "取消刷新不能丢失原页失败来源")
                self.assertEqual(page.locator('#discovery-grid .discovery-card-title').all_text_contents(), ['已有结果', '补齐结果'])
                page.locator('#discovery-refresh').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertEqual(calls[-1], (1, all_providers))
                self.assertNotIn('重试', page.locator('#discovery-load-more').inner_text())
                page.locator('#discovery-load-more').click()
                page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
                self.assertEqual(calls[-1], (2, all_providers), "成功刷新统一提交页码与已清除的重试范围")
                self.assertEqual(errors, [])

    def test_search_partial_page_retries_failed_sources_before_advancing(self):
        for width in (390, 1440):
            with self.subTest(width=width):
                calls = []
                first = [{"provider": "tmdb" if index == 1 else "bangumi", "media_type": "movie" if index == 1 else "tv", "external_id": str(index),
                          "title": f"第一页 {index}", "in_watchlist": index == 1} for index in range(1, 19)]
                second = {"provider": "bangumi", "media_type": "tv", "external_id": "20", "title": "第二页番组"}
                recovered = {"provider": "tmdb", "media_type": "movie", "external_id": "21", "title": "第二页恢复"}
                douban = {"provider": "douban", "media_type": "movie", "external_id": "22", "title": "第二页豆瓣"}
                responses = [
                    self.search_payload(items=first, has_more=True),
                    self.search_payload(items=[first[1], second], failed=("tmdb", "douban"), has_more=True),
                    self.search_payload(items=[first[0], recovered], failed=("douban",)),
                    self.search_payload(items=[douban]),
                    self.search_payload(items=[{**recovered, "external_id": "31", "title": "第三页"}]),
                ]

                def respond(params):
                    calls.append((int(params["page"][0]), params["providers"][0]))
                    payload = responses[len(calls) - 1]
                    providers = params["providers"][0].split(",")
                    failed = {error["provider"] for error in payload["errors"]}
                    payload.update(providers_attempted=providers,
                                   providers_succeeded=[name for name in providers if name not in failed])
                    return payload

                page, errors = self.open_catalogue(width=width, search_response=respond)
                self.submit_catalogue_search(page)
                page.evaluate("""() => {
                    window.originalSearchCards = [...document.querySelectorAll('#discovery-grid .discovery-card')];
                    window.scrollTo(0, 300);
                }""")
                scroll = page.evaluate("window.scrollY")
                for missing in ("TMDB", "豆瓣"):
                    page.locator("#discovery-load-more").evaluate("button => button.click()")
                    page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                    self.assertIn("重试", page.locator("#discovery-load-more").inner_text())
                    self.assertIn(missing, page.locator("#discovery-provider-status").get_attribute("aria-label") or "")
                    self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
                    self.assertEqual(page.evaluate("window.scrollY"), scroll)
                    self.assertTrue(page.evaluate("window.originalSearchCards.every(card => card.isConnected)"))
                    self.assertEqual(page.locator('[data-watchlist-key="tmdb:movie:1"]').get_attribute("aria-pressed"), "true")
                page.locator("#discovery-load-more").evaluate("button => button.click()")
                page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                self.assertEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
                self.assertNotIn("重试", page.locator("#discovery-load-more").inner_text())
                self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 21)
                page.locator("#discovery-load-more").evaluate("button => button.click()")
                page.wait_for_function("document.getElementById('discovery-load-more-row').hidden")
                self.assertEqual(calls, [(1, "tmdb,douban,bangumi"), (2, "tmdb,douban,bangumi"),
                                         (2, "tmdb,douban"), (2, "douban"), (3, "tmdb,douban,bangumi")])
                self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 22)
                self.assertEqual(errors, [])

    def test_search_partial_first_and_last_pages_allow_retry_without_more_results(self):
        for number, recovered_count in ((1, 0), (1, 1), (2, 0), (2, 1)):
            with self.subTest(page=number, recovered=recovered_count):
                calls = []
                first = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "已有结果"}
                recovered = {**first, "external_id": "2", "title": "恢复结果"}

                def respond(params):
                    calls.append((int(params["page"][0]), params["providers"][0]))
                    if len(calls) < number:
                        return self.search_payload(items=[first], has_more=True)
                    if len(calls) == number:
                        return self.search_payload(failed=("tmdb",))
                    return self.search_payload(items=[recovered] if recovered_count else [])

                page, errors = self.open_catalogue(search_response=respond)
                self.submit_catalogue_search(page)
                if number == 2:
                    page.locator("#discovery-load-more").click()
                    page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                self.assertTrue(page.locator("#discovery-load-more-row").is_visible())
                self.assertIn("重试", page.locator("#discovery-load-more").inner_text())
                self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
                page.locator("#discovery-load-more").click()
                page.wait_for_function("document.getElementById('discovery-load-more-row').hidden")
                self.assertEqual(calls[-1], (number, "tmdb"))
                self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), number - 1 + recovered_count)
                self.assertEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
                if number == 1 and not recovered_count:
                    self.assertIn("没有找到匹配的影视资料", page.locator(".discovery-state-empty").inner_text())
                else:
                    self.assertEqual(page.locator(".discovery-state-empty").count(), 0)
                self.assertEqual(errors, [])

    def test_search_failed_partial_retry_and_cached_search_keep_pending_page(self):
        calls = []
        first = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "原有结果"}
        partial = {"provider": "bangumi", "media_type": "tv", "external_id": "2", "title": "第二页结果"}
        recovered = {**first, "external_id": "3", "title": "故障恢复"}

        def respond(params):
            calls.append((int(params["page"][0]), params["providers"][0]))
            if len(calls) == 1:
                return self.search_payload(items=[first], has_more=True)
            if len(calls) == 2:
                return self.search_payload(items=[partial], failed=("tmdb",))
            if len(calls) == 3:
                payload = self.search_payload(failed=("tmdb",))
                payload.update(providers_attempted=["tmdb"], providers_succeeded=[])
                return payload
            return self.search_payload(items=[recovered])

        page, errors = self.open_catalogue(search_response=respond)
        self.submit_catalogue_search(page)
        for _ in range(2):
            page.locator("#discovery-load-more").click()
            page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
            self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 2)
        page.locator("#discovery-tab-douban-tv").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.submit_catalogue_search(page)
        self.assertEqual(len(calls), 3)
        self.assertIn("重试", page.locator("#discovery-load-more").inner_text())
        page.locator("#discovery-load-more").click()
        page.wait_for_function("document.getElementById('discovery-load-more-row').hidden")
        self.assertEqual(calls, [(1, "tmdb,douban,bangumi"), (2, "tmdb,douban,bangumi"), (2, "tmdb"), (2, "tmdb")])
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 3)
        self.assertEqual(errors, [])

    def test_search_partial_results_are_marked_incomplete_including_empty_results(self):
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "部分结果"}
        for items in ([card], []):
            with self.subTest(items=len(items)):
                page, errors = self.open_catalogue(
                    search_response=lambda _params: self.search_payload(items=items, failed=("douban",)),
                )
                self.submit_catalogue_search(page)
                status = page.locator("#discovery-provider-status")
                self.assertNotEqual(status.get_attribute("data-tone"), "ready")
                label = status.get_attribute("aria-label")
                assert label is not None
                self.assertIn("豆瓣", label)
                self.assertIn("不完整", page.locator("#discovery-live").inner_text())
                self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), len(items))
                self.assertEqual(page.locator(".discovery-state-error").count(), 0)
                if not items:
                    self.assertIn("不完整", page.locator(".discovery-state-empty").inner_text())
                self.assertEqual(errors, [])

    def test_search_keeps_douban_result_while_its_other_candidate_is_rate_limited(self):
        card = {"provider": "douban", "media_type": "tv", "external_id": "25754848", "title": "琅琊榜"}
        payload = self.search_payload(items=[card])
        payload.update(providers_attempted=["douban"], providers_succeeded=["douban"], errors=[{
            "provider": "douban", "code": "rate_limited", "retry_after": 120, "affected_items": 1,
        }])
        page, errors = self.open_catalogue(search_response=lambda _: payload)
        self.submit_catalogue_search(page)
        label = page.locator("#discovery-provider-status").get_attribute("aria-label") or ""
        self.assertIn("豆瓣 1 项待核验", label)
        self.assertIn("120 秒后重试", label)
        self.assertEqual(page.locator("#discovery-grid .discovery-card-title").all_text_contents(), ["琅琊榜"])
        self.assertEqual(errors, [])

    def test_douban_item_warning_does_not_block_search_pagination(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from app.discovery.models import ProviderUnavailable
        from app.discovery.search import DiscoverySearchService, DoubanSearchProvider, TMDBSearchProvider
        from tests.support import FakeJsonResponse, isolated_test_database

        with isolated_test_database():
            for fail_once in (False, True):
                with self.subTest(fail_once=fail_once):
                    suggest = Mock()
                    suggest.get.return_value = FakeJsonResponse([
                        {"id": str(3100 + index), "title": f"豆瓣候选{index}",
                         "type": "movie", "episode": "待核验"}
                        for index in range(3)
                    ])
                    detail = Mock()
                    detail.subject_media_type.return_value = "tv"
                    tmdb = Mock()
                    tmdb.get.side_effect = lambda _path, params: {
                        "total_pages": 2, "results": [{
                            "id": 2100 + params["page"], "media_type": "tv", "name": f"TMDB第{params['page']}页",
                        }],
                    }
                    bangumi = Mock(return_value=([], False))
                    if fail_once:
                        bangumi.side_effect = [ProviderUnavailable("模拟单页故障"), ([], False), ([], False)]
                    service = DiscoverySearchService(providers={
                        "tmdb": TMDBSearchProvider(tmdb),
                        "douban": DoubanSearchProvider(session=suggest, detail_client=detail),
                        "bangumi": SimpleNamespace(search=bangumi),
                    })
                    self.addCleanup(service.shutdown)
                    calls = []

                    def respond(params):
                        page_number = int(params["page"][0])
                        providers = params["providers"][0].split(",")
                        calls.append((page_number, providers))
                        return service.search(params["q"][0], page_number, providers).to_dict()

                    page, errors = self.open_catalogue(width=390, search_response=respond)
                    self.submit_catalogue_search(page)
                    load_more = page.locator("#discovery-load-more")
                    if fail_once:
                        self.assertIn("重试当前页", load_more.inner_text())
                        load_more.click()
                        page.wait_for_function("!document.getElementById('discovery-load-more').disabled")
                        self.assertEqual(calls[1], (1, ["bangumi"]))
                    self.assertIn("调取下一卷", load_more.inner_text())
                    load_more.click()
                    page.get_by_text("TMDB第2页", exact=True).wait_for()
                    self.assertTrue(page.locator("#discovery-load-more-row").is_hidden())
                    self.assertEqual([call.args[1]["page"] for call in tmdb.get.call_args_list], [1, 2])
                    self.assertEqual(detail.subject_media_type.call_count, 2)
                    self.assertIn("豆瓣 1 项待核验", page.locator("#discovery-live").inner_text())
                    self.assertEqual(errors, [])

    def test_search_successful_zero_results_remain_normal_empty_state(self):
        page, errors = self.open_catalogue(search_response=lambda _params: self.search_payload())
        self.submit_catalogue_search(page)
        self.assertEqual(page.locator(".discovery-state-error").count(), 0)
        self.assertEqual(page.locator(".discovery-state-empty").count(), 1)
        self.assertIn("没有找到匹配的影视资料", page.locator(".discovery-state-empty").inner_text())
        self.assertEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
        self.assertTrue(page.locator("#discovery-load-more-row").is_hidden())
        self.assertEqual(errors, [])

    def test_search_refresh_failure_preserves_existing_cards(self):
        calls = []
        card = {"provider": "tmdb", "media_type": "movie", "external_id": "1", "title": "保留结果"}

        def respond(params):
            number = int(params["page"][0])
            calls.append(number)
            return self.search_payload(failed=("tmdb", "douban", "bangumi")) if len(calls) == 3 else self.search_payload(
                items=[{**card, "external_id": str(number)}], has_more=number < 3,
            )

        page, errors = self.open_catalogue(search_response=respond)
        self.submit_catalogue_search(page)
        page.locator("#discovery-load-more").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        page.locator("#discovery-grid .discovery-card").evaluate_all("cards => window.originalSearchCards = cards")
        page.locator("#discovery-refresh").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertTrue(page.evaluate("window.originalSearchCards.every(card => card.isConnected)"))
        self.assertNotEqual(page.locator("#discovery-provider-status").get_attribute("data-tone"), "ready")
        self.assertEqual(page.locator(".discovery-state-empty").count(), 0)
        page.locator("#discovery-load-more").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertEqual(calls, [1, 2, 1, 3], "刷新失败仍从已提交的第 2 页继续")
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 3)
        page.locator("#discovery-refresh").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertEqual(calls, [1, 2, 1, 3, 1])
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 1)
        page.locator("#discovery-load-more").click()
        page.wait_for_function("!document.getElementById('discovery-refresh').disabled")
        self.assertEqual(calls, [1, 2, 1, 3, 1, 2], "刷新成功后从第 1 页重新续页")
        self.assertEqual(page.locator("#discovery-grid .discovery-card").count(), 2)
        self.assertEqual(errors, [])

    def test_detail_dates_fill_cards_and_saved_views_without_extra_requests(self):
        from playwright.sync_api import expect

        for width in (1440, 390):
            with self.subTest(width=width):
                cards = [
                    {"provider": "douban", "media_type": "tv", "external_id": "37560173", "title": "余红旧事", "year": ""},
                    {"provider": "douban", "media_type": "movie", "external_id": "37560173", "title": "同ID电影", "year": ""},
                    {"provider": "tmdb", "media_type": "tv", "external_id": "37560173", "title": "不同来源", "year": ""},
                ]
                detail = {**cards[0], "year": "2026", "release_date": "2026-10-01", "tmdb_id": "123"}
                requests = []
                page, errors = self.open_catalogue(width=width, cards=cards, details=detail, requests=requests)
                selector = '[data-media-key="douban:tv:37560173"]'
                page.locator(selector).first.evaluate("node => window.__originalCard = node")
                meta = page.locator(selector).first.locator('.discovery-card-source span').first
                self.assertEqual(meta.text_content(), "剧集")
                # shelf 使用 content-visibility:auto；DOM 附着不等于已完成可见文本布局。
                meta.scroll_into_view_if_needed()
                expect(meta).to_have_text("剧集", use_inner_text=True)
                page.locator(selector).first.locator('.discovery-card-open').click()
                page.locator('.discovery-detail-fields').wait_for()
                page.keyboard.press("Escape")
                page.locator('#discovery-detail-dialog').wait_for(state="hidden")
                self.assertTrue(page.locator(selector).first.evaluate("node => node === window.__originalCard"))
                for value in page.locator(selector + ' .discovery-card-source span:first-child').all_text_contents():
                    self.assertEqual(value, "2026-10-01")
                self.assertEqual(page.locator('[data-media-key="douban:movie:37560173"] .discovery-card-source span').first.inner_text(), "电影")
                self.assertEqual(page.locator('[data-media-key="tmdb:tv:37560173"] .discovery-card-source span').first.inner_text(), "剧集")
                page.locator('#discovery-tab-douban-tv').click()
                page.locator('#discovery-grid').wait_for(state="visible")
                page.locator('#discovery-tab-sections').click()
                page.locator('#discovery-sections').wait_for(state="visible")
                self.assertEqual(page.locator(selector).first.locator('.discovery-card-source span').first.inner_text(), "2026-10-01")
                self.assertEqual(sum('/detail/' in path for path in requests), 1)
                self.assertEqual(errors, [])

    def test_detail_dates_do_not_erase_known_year_or_cross_identity(self):
        cases = (
            ({"year": ""}, "2024"),
            ({"year": "2026"}, "2024"),
            ({"external_id": "other", "year": "2026"}, "剧集"),
            ({"year": "2026", "release_date": ""}, "2026"),
        )
        for detail_fields, expected in cases:
            with self.subTest(detail_fields=detail_fields):
                item = {"provider": "douban", "media_type": "tv", "external_id": "42", "title": "测试", "year": "" if "external_id" in detail_fields or "release_date" in detail_fields else "2024"}
                detail = {**item, **detail_fields, "tmdb_id": "1"}
                page, errors = self.open_catalogue(cards=[item], details=detail)
                card = page.locator('.discovery-card').first
                card.locator('.discovery-card-open').click()
                page.locator('.discovery-detail-fields').wait_for()
                page.keyboard.press("Escape")
                page.locator('#discovery-detail-dialog').wait_for(state="hidden")
                self.assertEqual(card.locator('.discovery-card-source span').first.inner_text(), expected)
                self.assertEqual(errors, [])

    def test_catalogue_meta_formats_weekday_and_keeps_year(self):
        page, errors = self.open_catalogue()
        meta = page.locator(".discovery-shelf").first.locator(".discovery-card-source span:first-child").all_text_contents()
        self.assertEqual(meta, ["2024", "周一 / 2025-10-01", "2023-07-21"])
        self.assertEqual(errors, [])

    def test_back_to_top_idle_focus_and_mobile_layout(self):
        for width, theme in ((1440, "light"), (390, "light"), (390, "dark")):
            with self.subTest(width=width, theme=theme):
                page, errors = self.open_catalogue(width=width, theme=theme)
                page.clock.install()
                button = page.locator("#discovery-back-to-top")
                self.assertTrue(button.is_hidden())
                page.evaluate("window.scrollTo(0, 1000)")
                button.wait_for(state="visible")
                bounds = button.bounding_box()
                assert bounds is not None
                self.assertGreaterEqual(bounds["width"], 44)
                self.assertGreaterEqual(bounds["height"], 44)
                self.assertLessEqual(bounds["x"] + bounds["width"], width)
                self.assertLessEqual(bounds["y"] + bounds["height"], 850)
                self.assertEqual(button.evaluate("element => getComputedStyle(element).position"), "fixed")
                # 同一滚动位置比较显隐，避开栏目 content-visibility 的正常按需布局。
                dimensions = button.evaluate("""element => {
                    const shown = document.documentElement.scrollHeight;
                    element.hidden = true;
                    const hidden = document.documentElement.scrollHeight;
                    element.hidden = false;
                    return [shown, hidden];
                }""")
                self.assertEqual(*dimensions)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                page.clock.fast_forward(2100)
                self.assertTrue(button.is_hidden())
                page.evaluate("window.scrollBy(0, 100)")
                button.wait_for(state="visible")
                button.hover()
                page.clock.fast_forward(2100)
                self.assertTrue(button.is_visible(), "悬停准备点击时不得自动消失")
                page.mouse.move(0, 0)
                button.focus()
                page.clock.fast_forward(2100)
                self.assertTrue(button.is_visible(), "键盘聚焦时不得自动消失")
                page.keyboard.press("Enter")
                page.wait_for_function("window.scrollY === 0")
                self.assertTrue(button.is_hidden())
                self.assertEqual(page.evaluate("document.activeElement.id"), "discovery-heading")
                self.assertEqual(errors, [])

    def test_back_to_top_does_not_cover_detail_dialog_or_survive_pagehide(self):
        page, errors = self.open_catalogue()
        button = page.locator("#discovery-back-to-top")
        page.evaluate("window.scrollTo(0, 1000)")
        button.wait_for(state="visible")
        page.evaluate("document.body.classList.add('discovery-modal-open')")
        self.assertTrue(button.is_hidden())
        page.evaluate("document.body.classList.remove('discovery-modal-open')")
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(button.is_hidden())
        page.evaluate("window.dispatchEvent(new Event('pageshow')); window.scrollBy(0, 100)")
        button.wait_for(state="visible")
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
