"""来源级成人媒体番号识别与 MetaTube 元数据客户端。

自动识别只接受原番号与 MetaTube 返回番号一致的结果，不回退普通 TMDB 链路；
人工选择则以 resolve 获取的真实详情为准，允许纠正未知或错误的原文件名。
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, TypedDict
from urllib.parse import quote, urlsplit

import requests

from app.logger import get_logger
from app.modules.media_probe import DV_NUMBERED_RELEASE
from app.modules.scraper import Candidate, MatchResult

logger = get_logger(__name__)

_DOMAIN_TOKEN_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:https?://)?(?:www\.)?"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|net|org|tv|cc|me|cn|xyz|site|club|info|top|vip|pro|io)(?![a-z0-9])"
    r"(?:[/\\][^\s\[\]【】()]*)?"
)
_URL_TOKEN_RE = re.compile(r"(?i)https?://[^\s\[\]【】()]+")
# 紧贴序号的独立 C 是发布尾缀，不属于番号；不吞掉任意字母/数字串。
_CODE_SUFFIX = r"(?:C(?![A-Z0-9]))?"
_FC2_RE = re.compile(r"(?i)(?<![A-Z0-9])FC2[\s._-]*(?:PPV[\s._-]*)?(\d{5,9})(?!\d)" + _CODE_SUFFIX)
_NAMED_PROVIDER_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(HEYZO|HEYDOUGA)[\s._-]*(\d{3,6})(?!\d)"
    + _CODE_SUFFIX
)
_DATE_PROVIDERS = r"1PONDO|CARIB(?:BEANCOM)?|PACOPACOMAMA|10MUSUME"
_DATE_PROVIDER_RE = re.compile(
    rf"(?i)(?<![A-Z0-9])({_DATE_PROVIDERS})"
    r"[\s._-]*(\d{6,8})[\s._-]+(\d{2,4})(?!\d)"
    + _CODE_SUFFIX
)
_DATE_PROVIDER_SUFFIX_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(\d{6,8})[\s._-]+(\d{2,4})[\s._-]+"
    rf"({_DATE_PROVIDERS})(?![A-Z0-9])"
)
# 支持数字厂牌及 T38 一类字母数字厂牌；后者须有分隔符，排除 S/E 季集前缀。
_GENERIC_CODE_RE = re.compile(
    r"(?i)(?<![A-Z0-9])((?:[0-9]{1,4})?[A-Z]{2,8}[A-Z0-9]{0,4}|"
    r"(?![SE][0-9])[A-Z][0-9]{2,4}|[A-Z])"
    r"[\s._-]+(\d{3,7}|\d{2}(?=C?(?![A-Z0-9])))(?!\d)"
    + _CODE_SUFFIX
)
_COMPACT_CODE_RE = re.compile(
    r"(?i)(?<![A-Z0-9])([A-Z]{2,7})(\d{3,5})" + _CODE_SUFFIX + r"(?![A-Z0-9])"
)
# DV 须为完整的连字符番号，可带独立 C 发布尾缀。
_DV_CODE_RE = re.compile(
    rf"(?i)(?<![A-Z0-9]){DV_NUMBERED_RELEASE}" + _CODE_SUFFIX + r"(?![A-Z0-9])"
)
_CODE_PREFIX_BLOCKLIST = {
    "AAC", "AC3", "AV1", "AVC", "BDMV", "CBR", "CD", "DDP", "DISC", "DISK", "DTS", "DV", "DVD",
    "EP", "EPISODE", "FILM", "FLAC", "H264", "H265", "HDR", "HEVC", "MOVIE",
    "MP3", "MP4", "MPEG", "PART", "PT", "REMUX", "SAMPLE", "SDR", "SEASON", "TRACK", "TRUEHD", "UHD",
    "VBR", "VIDEO", "WEB", "WEBRIP", "X264", "X265",
}
_RESOLUTION_HEIGHTS = ("480", "576", "720", "1080", "1440", "2160", "4320")
_RESOLUTION_HEIGHT_PATTERN = rf"(?:{'|'.join(_RESOLUTION_HEIGHTS)})"
_RELEASE_NOISE_RE = re.compile(
    rf"\b(?:(?:dv[\s._-]+)?(?:{_RESOLUTION_HEIGHT_PATTERN}p[0-9]{{0,3}}|[0-9]{{3,4}}x[0-9]{{3,4}})|"
    rf"dv[\s._-]+{_RESOLUTION_HEIGHT_PATTERN}|4k|8k|fhd|bluray|blu-ray|webrip|web-dl|h\.?26[45]|"
    r"hevc|avc|x26[45]|aac|flac|dts(?:-?hd)?|ddp?\d(?:\.\d)?|hdr10\+?|dv(?![\s._-]*\d))\b",
    re.IGNORECASE,
)
_MEDIA_EXTENSION = r"\.(?:mkv|mp4|avi|mov|wmv|flv|m2ts|ts|iso|rmvb|webm|strm)"
_MEDIA_EXTENSION_RE = re.compile(rf"{_MEDIA_EXTENSION}$", re.IGNORECASE)
_LTX_RELEASE_SUFFIX_RE = re.compile(
    rf"(?:[._-]LTX|[ \t]*\[LTX\])(?=(?:{_MEDIA_EXTENSION})?\s*$)", re.IGNORECASE,
)
_SAFE_CATEGORY_RE = re.compile(r"^[^\\/:*?\"<>|\x00-\x1f]{1,40}$")


@dataclass(frozen=True)
class NsfwIdentifier:
    code: str
    matched_text: str
    source: str
    confidence: float = 1.0


@dataclass(frozen=True)
class NsfwMultipart:
    """成人媒体分段标记。

    ``part_index`` 来自文件或来源目录中的明确数字分段。歧义需要人工核对，
    相互矛盾的明确标签也不能用顺序编号覆盖。
    """

    part_index: int | None = None
    token: str = ""
    ambiguous: bool = False
    reason: str = ""
    conflicting: bool = False


@dataclass(frozen=True)
class MetaTubeMetadata:
    provider: str
    external_id: str
    number: str
    title: str
    release_date: str = ""
    actors: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    maker: str = ""
    label: str = ""
    director: str = ""
    series: str = ""
    summary: str = ""
    score: float = 0.0
    cover_url: str = ""
    thumb_url: str = ""
    homepage: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def year(self) -> str:
        match = re.match(r"((?:19|20)\d{2})", self.release_date)
        return match.group(1) if match else ""

    @property
    def display_title(self) -> str:
        number = normalize_code(self.number)
        title = re.sub(r"\s+", " ", (self.title or "")).strip()
        title_key = _code_comparison_key(title)
        if number and title and any(
            alias and alias in title_key for alias in _code_alias_keys(number)
        ):
            return title
        return " ".join(part for part in (number, title) if part).strip()


_METATUBE_PROVIDER_PRIORITY = {
    # 数据完整度相同时优先使用更常见、身份编号更稳定的聚合源。
    "javbus": 40,
    "javdb": 30,
    "jav321": 20,
    "duga": 10,
}


def _equivalent_metatube_metadata(
    left: MetaTubeMetadata, right: MetaTubeMetadata,
) -> bool:
    """精确番号且年份不冲突时视为同一作品的跨源副本。

    成人片名是各元数据站点自行编写的描述文案，同一番号经常出现完全不同的
    标题前缀、宣传语和发布日期。精确番号才是稳定身份；标题不能反过来把
    同一作品拆成人工候选。只有双方都给出年份且年份矛盾时才保留人工确认。
    """
    if normalize_code(left.number) != normalize_code(right.number):
        return False
    return not (left.year and right.year and left.year != right.year)


def _metadata_quality_key(item: MetaTubeMetadata) -> tuple[int, ...]:
    populated = sum(bool(value) for value in (
        item.release_date, item.actors, item.genres, item.maker, item.label,
        item.director, item.series, item.summary, item.cover_url, item.thumb_url,
        item.homepage,
    ))
    canonical_external_id = int(
        _code_comparison_key(item.external_id) == _code_comparison_key(item.number)
    )
    return (
        populated,
        int(bool(item.cover_url)),
        int(bool(item.release_date)),
        min(len(item.actors), 20),
        min(len(item.genres), 20),
        min(len(item.summary), 5000),
        canonical_external_id,
        _METATUBE_PROVIDER_PRIORITY.get(item.provider.casefold(), 0),
    )


def _collapse_equivalent_metatube_results(
    rows: list[MetaTubeMetadata],
) -> list[MetaTubeMetadata]:
    """合并同一作品的跨 provider 副本，保留真实冲突供人工确认。"""
    clusters: list[list[MetaTubeMetadata]] = []
    for item in rows:
        for cluster in clusters:
            if all(_equivalent_metatube_metadata(item, member) for member in cluster):
                cluster.append(item)
                break
        else:
            clusters.append([item])

    collapsed: list[MetaTubeMetadata] = []
    for cluster in clusters:
        stable = sorted(
            cluster, key=lambda item: (item.provider.casefold(), item.external_id.casefold())
        )
        selected = max(stable, key=_metadata_quality_key)
        if len(cluster) > 1:
            raw = dict(selected.raw)
            raw["mediaflux_equivalent_sources"] = [
                {"provider": item.provider, "id": item.external_id}
                for item in stable
            ]
            raw["mediaflux_equivalent_source_count"] = len(cluster)
            selected = replace(selected, raw=raw)
        collapsed.append(selected)
    return sorted(
        collapsed, key=lambda item: (item.provider.casefold(), item.external_id.casefold())
    )


def normalize_code(value: str | int) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "").upper()).strip("-")
    text = re.sub(r"-+", "-", text)
    compact = text.replace("-", "")
    if compact.startswith("FC2PPV"):
        digits = re.sub(r"\D", "", compact[6:])
        return f"FC2-PPV-{digits}" if digits else text
    if text.startswith("FC2-") and not text.startswith("FC2-PPV-"):
        digits = re.sub(r"\D", "", text[4:])
        return f"FC2-PPV-{digits}" if digits else text
    return text


def _code_comparison_key(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", normalize_code(value))


def _code_alias_keys(number: str) -> tuple[str, ...]:
    """返回常见番号写法的紧凑比较键，避免标题重复追加番号。"""
    key = _code_comparison_key(number)
    aliases = [key] if key else []
    for prefix in ("1PONDO", "CARIB", "CARIBBEANCOM", "10MUSUME", "PACOPACOMAMA"):
        if key.startswith(prefix):
            remainder = key[len(prefix):]
            if len(remainder) >= 6:
                aliases.append(remainder)
            break
    return tuple(dict.fromkeys(aliases))


def clean_nsfw_release_text(value: str, strip_domains: str = "") -> str:
    text = _URL_TOKEN_RE.sub(" ", value or "")
    filename = bool(_MEDIA_EXTENSION_RE.search(text))

    def strip_domain(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.lower().startswith("www.") or "/" in token or "\\" in token:
            return " "
        marker = re.search(r"(?i)(?<![a-z0-9])www\.", token)
        if marker:
            return token[:marker.start()] + " "
        # 裸域名可能与发布名连写；仅在文件名内保留共享解析器认可的前导番号和分段。
        identifier = _extract_nsfw_identifier(token) if filename else None
        if identifier and token.startswith(identifier.matched_text):
            end = len(identifier.matched_text)
            for pattern in (_MULTIPART_LABEL_RE, _MULTIPART_NUMERIC_RE, _MULTIPART_ALPHA_RE):
                part = pattern.match(token[end:])
                if part:
                    end += part.end()
                    break
            if _DOMAIN_TOKEN_RE.fullmatch(token[end:].lstrip("._-")):
                return token[:end] + " "
        return " "

    text = _DOMAIN_TOKEN_RE.sub(strip_domain, text)
    configured = {
        item.strip().lower().lstrip(".")
        for item in re.split(r"[,，\s]+", (strip_domains or ""))
        if item.strip()
    }
    for domain in sorted(configured, key=len, reverse=True):
        if not re.fullmatch(r"[a-z0-9.-]{3,120}", domain):
            continue
        text = re.sub(
            rf"(?i)(?<![a-z0-9])(?:https?://)?(?:www\.)?{re.escape(domain)}(?![a-z0-9])"
            rf"(?:[/\\][^\s\[\]【】()]*)?",
            " ", text,
        )
    text = _LTX_RELEASE_SUFFIX_RE.sub("", text)
    text = _RELEASE_NOISE_RE.sub(" ", text.replace("_", " "))
    return re.sub(r"\s+", " ", text).strip()


def extract_nsfw_identifier(value: str, strip_domains: str = "") -> NsfwIdentifier | None:
    return _extract_nsfw_identifier(clean_nsfw_release_text(value, strip_domains))


def _extract_nsfw_identifier(text: str) -> NsfwIdentifier | None:
    """单一番号语法；清洗边界和公开提取入口共用，不从 URL 恢复身份。"""
    match = _FC2_RE.search(text)
    if match:
        return NsfwIdentifier(f"FC2-PPV-{match.group(1)}", match.group(0), "fc2")
    # 厂牌可以在日期前或后；保留完整匹配片段供清洗和分段定位共用。
    for regex, groups in ((_DATE_PROVIDER_RE, (1, 2, 3)), (_DATE_PROVIDER_SUFFIX_RE, (3, 1, 2))):
        match = regex.search(text)
        if match:
            code = "-".join(match.group(index).upper() for index in groups)
            return NsfwIdentifier(code, match.group(0), "date-provider")
    match = _NAMED_PROVIDER_RE.search(text)
    if match:
        return NsfwIdentifier(
            f"{match.group(1).upper()}-{match.group(2)}",
            match.group(0),
            "named-provider",
        )
    for regex, source in ((_GENERIC_CODE_RE, "generic"), (_COMPACT_CODE_RE, "compact")):
        for match in regex.finditer(text):
            prefix = match.group(1).upper()
            number = match.group(2)
            if prefix.lstrip("0123456789") in _CODE_PREFIX_BLOCKLIST:
                continue
            # 单字母厂牌只接收长序号；S/E 季集标记不作为番号。
            if len(prefix) == 1 and (prefix in {"S", "E"} or len(number) < 4):
                continue
            # 短番号和单字母厂牌须紧贴连字符，避免吞掉日期、剧集编号或片名后的年份。
            if (len(number) == 2 or len(prefix) == 1) and not match.group(0).upper().startswith(f"{prefix}-{number}"):
                continue
            # 片名后的年份保持保守；数字开头厂牌或 T38-1999 这种明确写法除外。
            if (
                not prefix[0].isdigit() and len(number) == 4 and 1900 <= int(number) <= 2099
                and not (prefix[1:].isdigit() and match.group(0).upper().startswith(f"{prefix}-{number}"))
            ):
                continue
            return NsfwIdentifier(f"{prefix}-{number}", match.group(0), source)
    # DV 也是杜比视界缩写，优先采用其他厂牌，排除易混淆的年份和裸规格号。
    for match in _DV_CODE_RE.finditer(text):
        number = match["number"]
        token = match.group(0)
        if len(number) == 4 and 1900 <= int(number) <= 2099:
            continue
        if number in _RESOLUTION_HEIGHTS and not token.upper().endswith("C"):
            continue
        return NsfwIdentifier(f"DV-{number}", token, "dv")
    return None


_MULTIPART_LABEL_RE = re.compile(
    r"(?i)^[\s._\-]*(?:CD|DISC|DISK|PART|PT)[\s._\-]*(\d{1,2})(?=$|[\s._\-])"
)
_MULTIPART_DISC_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(?:CD|DISC|DISK)[\s._-]*(\d{1,2})(?![A-Z0-9])"
)
_MULTIPART_NUMERIC_RE = re.compile(r"^[\s._\-]+(\d{1,2})(?=$|[\s._\-])")
_MULTIPART_ALPHA_RE = re.compile(
    r"(?i)^[\s._\-]*(?:CD|DISC|DISK|PART|PT)?[\s._\-]*([AB])(?=$|[\s._\-])"
)
_LEADING_RELEASE_YEAR_RE = re.compile(r"^(?:19|20)\d{2}(?=$|[\s._\-])")


def _identifier_span(value: str, identifier: NsfwIdentifier) -> tuple[str, int, int] | None:
    """定位解析器已经接受的原始片段，不从标准番号反向猜测另一套语法。"""
    cleaned = (value or "")
    match = re.search(
        r"(?i)(?<![A-Z0-9])" + re.escape(identifier.matched_text) + r"(?![A-Z0-9])",
        cleaned,
    )
    return (cleaned, match.start(), match.end()) if match else None


def extract_nsfw_multipart(
    value: str, strip_domains: str = "", *, parent_path: str = "", title: str = "",
) -> NsfwMultipart | None:
    """合并同一作品的文件分段和直属路径中的独立分碟目录。"""
    cleaned = clean_nsfw_release_text(value, strip_domains)
    identifier = _extract_nsfw_identifier(cleaned)
    directory_labels: list[re.Match[str]] = []
    for component in reversed(re.split(r"[/\\]+", parent_path or "")):
        if directory_identity := extract_nsfw_identifier(component, strip_domains):
            if identifier is None:
                identifier = directory_identity
            elif _code_comparison_key(identifier.code) != _code_comparison_key(directory_identity.code):
                directory_labels.clear()
            break
        if label := _MULTIPART_DISC_RE.fullmatch(component.strip()):
            directory_labels.append(label)
    if identifier is None:
        return None

    filename = _MEDIA_EXTENSION_RE.sub("", cleaned.rstrip())
    if title:
        # 显示标题可能包含番号，去掉它后保留文件名中用作发行边界的原番号。
        title_identifier = _extract_nsfw_identifier(title)
        if title_identifier and _code_comparison_key(title_identifier.code) == _code_comparison_key(identifier.code):
            title = re.sub(re.escape(title_identifier.matched_text), " ", title, count=1, flags=re.IGNORECASE)
        title_words = re.findall(r"[^\W_]+", title)
        if title_words:
            title_pattern = r"[\W_]+".join(re.escape(word) for word in title_words)
            filename = re.sub(rf"(?i)(?<!\w){title_pattern}(?!\w)", " ", filename, count=1)
    located = _identifier_span(filename, identifier)
    suffix = filename[located[2]:] if located else ""
    tight = _MULTIPART_LABEL_RE.match(suffix) or _MULTIPART_NUMERIC_RE.match(suffix)
    alpha = _MULTIPART_ALPHA_RE.match(suffix)
    file_labels = list(_MULTIPART_DISC_RE.finditer(filename))
    if tight and 1 <= int(tight.group(1)) <= 99:
        file_labels.insert(0, tight)
    parts = {int(label.group(1)) for label in (*file_labels, *directory_labels) if int(label.group(1))}
    if len(parts) > 1:
        evidence = "、".join(dict.fromkeys(
            f"{source} {label.group(0).strip(' ._-')}"
            for source, labels in (("文件名", file_labels), ("目录", directory_labels))
            for label in labels if int(label.group(1))
        ))
        return NsfwMultipart(
            ambiguous=True, reason=f"分段编号冲突（{evidence}），请人工核对", conflicting=True,
        )
    if parts:
        index = parts.pop()
        label = next(label for label in (*file_labels, *directory_labels) if int(label.group(1)) == index)
        token = label.group(0).strip(" ._-")
        return NsfwMultipart(index, token, False, "numeric_suffix" if token.isdigit() else "explicit_label")
    if alpha:
        token = alpha.group(0).strip(" ._-")
        return NsfwMultipart(None, token, True, "字母分段无法安全确定先后顺序")
    return None


def clean_nsfw_archive_title(value: str, strip_domains: str = "") -> str:
    """生成无元数据时可直接归档的安全标题。

    优先保留标准番号；仅当文件名在去除站点、扩展名、分段和技术噪声后仍有
    可读描述时才追加描述，避免把下载站域名或编码信息写入媒体库。
    """
    identifier = extract_nsfw_identifier(value, strip_domains)
    cleaned = clean_nsfw_release_text(value, strip_domains)
    cleaned = _MEDIA_EXTENSION_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"^[\s@._\-]+|[\s@._\-]+$", "", cleaned)
    if identifier is None:
        return re.sub(r"[._]+", " ", cleaned).strip()

    located = _identifier_span(cleaned, identifier)
    code = normalize_code(identifier.code)
    if located is None:
        return code
    _text, _start, end = located
    tail = cleaned[end:]
    tail = _MULTIPART_LABEL_RE.sub(" ", tail, count=1)
    tail = _MULTIPART_NUMERIC_RE.sub(" ", tail, count=1)
    tail = _MULTIPART_ALPHA_RE.sub(" ", tail, count=1)
    tail = _MULTIPART_DISC_RE.sub(" ", tail)
    tail = re.sub(r"^[\s@._\-]+", "", tail)
    tail = _LEADING_RELEASE_YEAR_RE.sub(" ", tail, count=1)
    tail = re.sub(r"^[\s@._\-]+", "", tail)
    tail = re.sub(r"[._]+", " ", tail)
    tail = re.sub(r"\s+", " ", tail).strip(" -_.@")
    return f"{code} {tail}".strip() if tail else code


class CleanTitleMetadata(TypedDict):
    number: str
    title: str
    fallback: bool


class CleanTitleCandidate(TypedDict):
    provider: str
    external_id: str
    tmdb_id: str
    media_type: str
    title: str
    year: str
    score: float
    support: int
    metadata: CleanTitleMetadata


def build_clean_title_candidate(value: str, strip_domains: str = "") -> CleanTitleCandidate | None:
    """为 MetaTube 无结果的明确番号生成“清洗标题后入库”候选。"""
    identifier = extract_nsfw_identifier(value, strip_domains)
    if identifier is None:
        return None
    title = clean_nsfw_archive_title(value, strip_domains)
    if not title:
        return None
    code = normalize_code(identifier.code)
    return {
        "provider": "clean_title",
        "external_id": code,
        "tmdb_id": "",
        "media_type": "movie",
        "title": title,
        "year": "",
        "score": 1.0,
        "support": 1,
        "metadata": {"number": code, "title": title, "fallback": True},
    }

def validate_category_name(value: str) -> str:
    category = (value or "成人内容").strip()
    if not _SAFE_CATEGORY_RE.fullmatch(category) or category in {".", ".."}:
        raise ValueError("成人内容分类名不能包含路径分隔符或非法字符")
    return category


class MetaTubeError(RuntimeError):
    """MetaTube 可恢复错误；调用方应回退既有识别链路。"""


class MetaTubeDetailError(MetaTubeError):
    """所选来源的详情读取失败，尚未授予其他候选的整理权限。"""


class MetaTubeIdentityMismatch(MetaTubeDetailError):
    """详情指向另一来源或条目。只保留不符这一事实，不附带错配的响应。"""


class MetaTubeClient:
    def __init__(
        self,
        endpoint: str,
        token: str = "",
        *,
        timeout: float = 8.0,
        session: requests.Session | None = None,
    ) -> None:
        endpoint = (endpoint or "").strip().rstrip("/")
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("MetaTube 服务地址必须是有效的 HTTP/HTTPS URL")
        self.endpoint = endpoint
        self.token = (token or "").strip()
        self.timeout = max(2.0, min(float(timeout or 8.0), 30.0))
        self._owns_session = session is None
        self.session = session or requests.Session()
        self._close_lock = threading.Lock()
        self._closed = False

    def close(self) -> bool:
        """释放内部创建的 requests Session；注入 Session 仍由调用方管理。"""
        with self._close_lock:
            if self._closed:
                return True
            if self._owns_session:
                close = getattr(self.session, "close", None)
                if callable(close):
                    try:
                        closed = close()
                    except Exception:
                        return False
                    if closed is False:
                        return False
            self._closed = True
            return True

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "MediaFlux/MetaTube"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        try:
            response = self.session.get(
                f"{self.endpoint}{path}",
                params=params or {},
                headers=self._headers(),
                timeout=self.timeout,
                allow_redirects=False,
            )
            status = response.status_code
            if 300 <= status < 400:
                raise MetaTubeError("MetaTube 服务不允许 HTTP 重定向")
            if status >= 400:
                raise MetaTubeError(f"HTTP {status}")
            payload = response.json()
        except requests.Timeout as exc:
            raise MetaTubeError("MetaTube 请求超时") from exc
        except (TypeError, ValueError) as exc:
            raise MetaTubeError("MetaTube 返回了无效数据") from exc
        except requests.RequestException as exc:
            raise MetaTubeError("MetaTube 连接失败") from exc
        if not isinstance(payload, dict):
            raise MetaTubeError("MetaTube 返回格式无效")
        if payload.get("error"):
            # 上游错误正文可能带有地址或凭据，不直接放入日志和确认卡。
            raise MetaTubeError("MetaTube 返回查询错误")
        if "data" not in payload:
            raise MetaTubeError("MetaTube 返回缺少 data 字段")
        return payload.get("data")

    @staticmethod
    def _metadata(item: dict[str, Any]) -> MetaTubeMetadata | None:
        if not isinstance(item, dict):
            return None

        def scalar(value: Any) -> str:
            if value is None or isinstance(value, (dict, list, tuple, set)):
                return ""
            return str(value).strip()

        def strings(value: Any) -> tuple[str, ...]:
            values = value if isinstance(value, (list, tuple, set)) else (value,)
            return tuple(text for raw in values if (text := scalar(raw)))

        def safe_float(value: Any) -> float:
            try:
                return float(value or 0)
            except (TypeError, ValueError, OverflowError):
                return 0.0

        provider = scalar(item.get("provider"))
        external_id = scalar(item.get("id"))
        number_value = item.get("number")
        number = normalize_code(number_value) if isinstance(number_value, (str, int)) else ""
        title = re.sub(r"\s+", " ", scalar(item.get("title"))).strip()
        if not provider or not external_id or not any(char.isdigit() for char in number) or not title:
            return None
        release = scalar(item.get("release_date"))
        if release:
            try:
                release = datetime.fromisoformat(release.replace("Z", "+00:00")).date().isoformat()
            except ValueError:
                release = release[:10]
        return MetaTubeMetadata(
            provider=provider,
            external_id=external_id,
            number=number,
            title=title,
            release_date=release,
            actors=strings(item.get("actors")),
            genres=strings(item.get("genres")),
            maker=scalar(item.get("maker")),
            label=scalar(item.get("label")),
            director=scalar(item.get("director")),
            series=scalar(item.get("series")),
            summary=scalar(item.get("summary")),
            score=safe_float(item.get("score")),
            cover_url=scalar(item.get("big_cover_url")) or scalar(item.get("cover_url")),
            thumb_url=scalar(item.get("big_thumb_url")) or scalar(item.get("thumb_url")),
            homepage=scalar(item.get("homepage")),
            raw=dict(item),
        )

    def search_exact(self, code: str) -> list[MetaTubeMetadata]:
        normalized = normalize_code(code)
        data = self._get(
            "/v1/movies/search",
            params={"q": normalized, "provider": "", "fallback": "true"},
        )
        if not isinstance(data, list):
            raise MetaTubeError("MetaTube 搜索结果格式无效")
        exact: list[MetaTubeMetadata] = []
        for item in data[:50]:
            metadata = self._metadata(item)
            if metadata and normalize_code(metadata.number) == normalized:
                exact.append(metadata)
        return sorted(exact, key=lambda item: (item.provider.casefold(), item.external_id))

    def get_movie(self, provider: str, external_id: str) -> MetaTubeMetadata:
        provider = (provider or "").strip()
        external_id = (external_id or "").strip()
        try:
            if not provider or not external_id:
                raise MetaTubeError("MetaTube 媒体身份不完整")
            safe_provider = quote(provider, safe="")
            safe_id = quote(external_id, safe="")
            data = self._get(f"/v1/movies/{safe_provider}/{safe_id}", params={"lazy": "true"})
            metadata = self._metadata(data) if isinstance(data, dict) else None
            if metadata is None:
                raise MetaTubeError("MetaTube 详情格式无效（缺少有效番号或必需字段）")
        except MetaTubeError as exc:
            raise MetaTubeDetailError(f"{provider} 详情核验失败（{exc}）") from exc
        if metadata.provider.casefold() != provider.casefold():
            raise MetaTubeIdentityMismatch(f"{provider} 详情核验失败（MetaTube 详情来源与所选候选不一致）")
        if metadata.external_id != external_id:
            raise MetaTubeIdentityMismatch(f"{provider} 详情核验失败（MetaTube 详情条目与所选候选不一致）")
        return replace(metadata, provider=provider)


_CACHE_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, list[MetaTubeMetadata] | None, str]] = {}
_INFLIGHT: dict[str, threading.Event] = {}
_CACHE_MAX = 256


def clear_nsfw_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
        waiting = list(_INFLIGHT.values())
        _INFLIGHT.clear()
    for event in waiting:
        event.set()


def _cache_key(endpoint: str, token: str, code: str) -> str:
    scope = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:12]
    return f"{endpoint.rstrip('/')}|{scope}|{normalize_code(code)}"


def _cache_get(key: str) -> tuple[list[MetaTubeMetadata] | None, str] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item is None:
            return None
        expires_at, value, error = item
        if expires_at <= now:
            _CACHE.pop(key, None)
            return None
        return value, error


def _cache_put(key: str, value: list[MetaTubeMetadata] | None, error: str, ttl: int) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            oldest = min(_CACHE, key=lambda item: _CACHE[item][0])
            _CACHE.pop(oldest, None)
        _CACHE[key] = (time.monotonic() + max(1, ttl), value, error)


class NsfwRecognizer:
    def __init__(
        self,
        endpoint: str,
        token: str = "",
        *,
        strip_domains: str = "",
        timeout: float = 8.0,
        session: requests.Session | None = None,
    ) -> None:
        self.client = MetaTubeClient(endpoint, token, timeout=timeout, session=session)
        self.strip_domains = (strip_domains or "")
        self._close_lock = threading.Lock()
        self._closed = False

    def close(self) -> bool:
        """幂等释放识别器持有的 MetaTube 客户端。"""
        with self._close_lock:
            if self._closed:
                return True
            try:
                closed = self.client.close()
            except Exception:
                return False
            if closed is False:
                return False
            self._closed = True
            return True

    def candidates(self, value: str) -> list[Candidate]:
        identifier = extract_nsfw_identifier(value, self.strip_domains)
        return self._candidates_for_code(identifier.code) if identifier is not None else []

    def _candidates_for_code(self, code: str) -> list[Candidate]:
        key = _cache_key(self.client.endpoint, self.client.token, code)
        cached = _cache_get(key)
        if cached is None:
            with _CACHE_LOCK:
                cached = _cache_get(key)
                pending = _INFLIGHT.get(key)
                leader = cached is None and pending is None
                if leader:
                    pending = threading.Event()
                    _INFLIGHT[key] = pending
            if cached is None and not leader:
                assert pending is not None
                pending.wait(self.client.timeout + 1.0)
                cached = _cache_get(key)
                if cached is None:
                    return []
            if cached is None and leader:
                try:
                    try:
                        rows = self.client.search_exact(code)
                    except (MetaTubeError, TypeError, ValueError, OverflowError) as exc:
                        _cache_put(key, None, str(exc), 30)
                        logger.info(
                            "MetaTube 番号查询暂不可用 code=%s reason=%s",
                            code, str(exc),
                        )
                        return []
                    _cache_put(key, rows, "", 21_600 if rows else 120)
                finally:
                    with _CACHE_LOCK:
                        finished = _INFLIGHT.pop(key, None)
                    if finished is not None:
                        finished.set()
            else:
                assert cached is not None
                rows, error = cached
                if error or rows is None:
                    return []
        else:
            rows, error = cached
            if error or rows is None:
                return []
        rows = _collapse_equivalent_metatube_results(list(rows))
        result: list[Candidate] = []
        for item in rows:
            result.append(Candidate(
                tmdb_id="",
                title=item.display_title,
                year=item.year,
                score=1.0,
                media_type="movie",
                original_title=item.title,
                overview=item.summary,
                poster_path=item.cover_url,
                release_date=item.release_date,
                provider="metatube",
                external_id=f"{item.provider}:{item.external_id}",
                metadata=dict(item.raw),
            ))
        return result

    def match(self, filename: str, parent_path: str = "") -> MatchResult | None:
        file_identity = extract_nsfw_identifier(filename, self.strip_domains)
        parent_identity = next((
            identity for component in reversed(re.split(r"[/\\]+", parent_path or ""))
            if (identity := extract_nsfw_identifier(component, self.strip_domains)) is not None
        ), None)
        identity = file_identity or parent_identity
        if identity is None:
            return None
        conflict = bool(
            file_identity and parent_identity
            and _code_comparison_key(file_identity.code) != _code_comparison_key(parent_identity.code)
        )
        reason = (
            f"文件番号 {file_identity.code} 与目录番号 {parent_identity.code} 不一致，请人工确认"
            if conflict and file_identity and parent_identity else ""
        )
        candidates = self._candidates_for_code(identity.code)
        if not candidates:
            if reason:
                return MatchResult(
                    title=identity.code, media_type="movie", need_confirm=True,
                    status="low_confidence", matched_by="metatube_source_conflict",
                    error=reason, threshold=1.0, provider="metatube",
                )
            return None
        candidate = candidates[0]
        ambiguous = conflict or len(candidates) > 1
        try:
            equivalent_source_count = max(1, int(
                candidate.metadata.get("mediaflux_equivalent_source_count") or 1
            ))
        except (TypeError, ValueError, OverflowError):
            equivalent_source_count = 1
        return MatchResult(
            tmdb_id="",
            title=candidate.title,
            year=candidate.year,
            media_type="movie",
            confidence=1.0,
            candidates=candidates,
            need_confirm=ambiguous,
            error=reason or ("同一番号存在相互冲突的元数据，请人工选择" if ambiguous else ""),
            status="ambiguous" if ambiguous else "matched",
            matched_by=(
                "metatube_source_conflict" if conflict else
                "metatube_equivalent_sources" if equivalent_source_count > 1 else "metatube_exact"
            ),
            threshold=1.0,
            provider="metatube",
            external_id=candidate.external_id,
            metadata=dict(candidate.metadata),
        )

    def resolve(self, external_id: str) -> tuple[MatchResult, dict[str, Any]]:
        provider, separator, item_id = (external_id or "").partition(":")
        if not separator or not provider or not item_id:
            raise MetaTubeError("MetaTube 媒体身份无效")
        item = self.client.get_movie(provider, item_id)
        detail = dict(item.raw)
        detail.update({
            "provider": item.provider,
            "id": item.external_id,
            "number": item.number,
            "title": item.display_title,
            "original_title": item.title,
            "release_date": item.release_date,
            "overview": item.summary,
            "genres": [{"name": genre} for genre in item.genres],
            "poster_url": item.cover_url,
            "backdrop_url": item.thumb_url,
            "homepage": item.homepage,
            "actors": list(item.actors),
            "maker": item.maker,
            "label": item.label,
            "director": item.director,
            "series": item.series,
        })
        match = MatchResult(
            title=item.display_title,
            year=item.year,
            media_type="movie",
            confidence=1.0,
            status="matched",
            matched_by="metatube_manual",
            threshold=1.0,
            provider="metatube",
            external_id=f"{item.provider}:{item.external_id}",
            metadata=detail,
        )
        return match, detail
