from __future__ import annotations

from app.clients.http import HttpError


INDEXER_ACCESS_COOLDOWN_MESSAGE = "此前检索遇到访问限制或验证提示，站点暂时冷却，本次未发起请求"
BTBTLA_TAB_COVERAGE_MESSAGE = "默认范围未包含 720p、480p 和 Other 分栏，可指定 720p 或 480p 检索"

KPKUANG_SEARCH_CHALLENGE_MESSAGE = "搜索接口要求人机验证，本次未完成检索"
KPKUANG_RESOURCE_CHALLENGE_MESSAGE = "作品详情或资源页要求人机验证，本次未完成资源核验"
KPKUANG_SEARCH_RESTRICTED_MESSAGE = "搜索接口访问受限，本次未完成检索"
KPKUANG_RESOURCE_RESTRICTED_MESSAGE = "作品详情或资源页访问受限，本次未完成资源核验"
KPKUANG_SEARCH_POSSIBLE_CHALLENGE_MESSAGE = "搜索接口出现疑似访问验证特征，本次未完成检索"
KPKUANG_RESOURCE_POSSIBLE_CHALLENGE_MESSAGE = "作品详情或资源页出现疑似访问验证特征，本次未完成资源核验"
KPKUANG_COPY_MESSAGE = "资源列表中的磁力链接未能全部核验，请查看站点资源页"
KPKUANG_RESOURCE_STRUCTURE_MESSAGE = "作品详情或资源页缺少可识别的正文结构，本次未完成资源核验"
KPKUANG_SEARCH_INCONCLUSIVE_MESSAGE = "站点暂未返回可核验的搜索结果，请稍后重试"


class IndexerError(HttpError):
    """Indexer domain error with a stable public code and safe message."""

    code = "indexer_error"
    default_public_message = "资源索引服务暂不可用"


class IndexerValidationError(IndexerError, ValueError):
    code = "validation_error"
    default_public_message = "搜索参数无效"


class IndexerQueryRejected(IndexerError):
    code = "query_rejected"
    default_public_message = "关键词长度或字符不受该站点支持，请换用完整片名或别名"


class IndexerChallengeRequired(IndexerError):
    code = "challenge_required"
    default_public_message = "站点要求人机验证，本次未完成检索"


class IndexerUnavailable(IndexerError):
    code = "unavailable"
    default_public_message = "索引站点暂不可用"


class IndexerTimeout(IndexerError):
    code = "timeout"
    default_public_message = "索引站点响应超时"


class IndexerRateLimited(IndexerError):
    code = "rate_limited"
    default_public_message = "索引站点请求过于频繁"


class IndexerResultNotFound(IndexerError, LookupError):
    code = "result_not_found"
    default_public_message = "资源结果不存在"


class IndexerResultExpired(IndexerError, LookupError):
    code = "result_expired"
    default_public_message = "资源结果已过期"
