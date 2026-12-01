"""发布名识别使用的纯文本归一化与候选清洗。"""
from __future__ import annotations

import re
import unicodedata

from app.modules.special_media import is_special_media_name


_CLASSIFIED_ANIMATION_KINDS = frozenset({"国漫", "國漫", "日漫", "美漫", "韩漫", "韓漫", "动漫", "動漫", "动画", "動畫"})
_MISSING_EPISODE_BRACKET = re.compile(
    r"(?i)^(?P<prefix>(?:\[[^\[\]\r\n]+\]){5})"
    r"\[(?P<episode>\d{1,3}(?:v\d+)?)"
    r"(?P<tail>\[(?:GB|BIG5|CHS|CHT)\](?:\[[^\[\]\r\n]+\])+)$"
)
_BRACKET_REPAIR_SPECIAL_KIND = re.compile(
    r"(?i)剧场版|劇場版|电影版|電影版|映画|特别篇|特別篇|番外|特典|花絮|"
    r"(?<![A-Za-z])(?:movies?|films?)(?![A-Za-z])"
)

_AUDIO_CODEC_PATTERN = (
    r'(?:true[ ._-]?hd|dts(?:[ ._-]*(?:hd|x))?(?:[ ._-]*(?:ma|hra))?|'
    r'ddp|eac3|ac3|aac|flac|mp3|opus)'
    r'(?:[ ._-]*atmos)?(?:[ ._-]*[1-8][ ._-]?[01](?:[ ._-][24])?)?'
)
_VIDEO_CODEC_PATTERN = r'(?:h[ ._-]?26[45]|x26[45]|hevc|avc|vc[ ._-]?1|mpeg[ ._-]?2)'
_CODEC_TOKEN = re.compile(rf'(?i)\b(?:{_AUDIO_CODEC_PATTERN}|{_VIDEO_CODEC_PATTERN})\b')
_EXPLICIT_TITLE_SEPARATOR = re.compile(r"[|｜]|\s+(?i:a[ .]*k[ .]*a\.?)\s+")


_MEDIA_FILE_SUFFIX = re.compile(
    r"(?i)\.(?:mkv|mp4|ts|m2ts|mts|avi|mov|m4v|webm|mpeg|mpg|wmv|flv|"
    r"vob|tp|f4v|rm|rmvb|nfo|srt|ass|ssa|sup|vtt|sub|idx|jpg|jpeg|png|webp)$"
)


def strip_media_file_suffix(value: str) -> str:
    """只剥离已知媒体或伴随文件扩展名，保留目录名中的普通点号。"""
    return _MEDIA_FILE_SUFFIX.sub("", (value or ""))


def normalize_release_brackets(value: str) -> str:
    """补齐分类动画字段链中 ``[20[GB]`` 缺失的集号右括号。

    仅接受发布组、分类、双语标题、年份、单集、语言和技术标签的完整链。
    不修任意嵌套括号，不把体积、整包范围或特别篇编号改成正片集号。
    调用方保留原始名称，此投影只用于现有清洗和位置解析。
    """
    stem = strip_media_file_suffix(value)
    match = _MISSING_EPISODE_BRACKET.fullmatch(stem)
    if match is None:
        return value
    fields = re.findall(r"\[([^\[\]]+)\]", match.group("prefix"))
    if (
        fields[1] not in _CLASSIFIED_ANIMATION_KINDS
        or not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", fields[2])
        or not re.search(r"[A-Za-z]", fields[3])
        or re.search(r"[\u3040-\u30ff\u3400-\u9fff]", fields[3])
        or not re.fullmatch(r"(?:19|20)\d{2}", fields[4])
        or int(match.group("episode").lower().partition("v")[0]) == 0
        or _BRACKET_REPAIR_SPECIAL_KIND.search(stem)
        or is_special_media_name(stem)
    ):
        return value
    tail = match.group("tail")
    if not (
        re.search(r"(?i)\b(?:[48]k|(?:480|576|720|1080|1440|2160|4320)[pi])\b", tail)
        and re.search(rf"(?i)\b{_VIDEO_CODEC_PATTERN}\b", tail)
    ):
        return value
    position = match.end("episode")
    return value[:position] + "]" + value[position:]


def normalize_release_text(value: object, *, strip_chars: str = " ._-·") -> str:
    """统一发布名空白与边界分隔符，不删除任何语义词。"""
    return re.sub(r"\s+", " ", str(value or "")).strip(strip_chars)


def _unique_text(values) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = normalize_release_text(value)
        key = _comparison_key(text)
        if text and key and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _comparison_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", (value or ""))
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    # 保留汉字、日文假名与韩文/Jamo。只保留汉字会把日文标题压缩成少量
    # 共同汉字，造成不同作品在宽松模式下被误判为高度相似。
    return re.sub(
        r"[^a-z0-9\u3040-\u30ff\u31f0-\u31ff\u3400-\u9fff"
        r"\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]+",
        " ",
        normalized.lower(),
    ).strip()


def _is_informative_slash_title_part(value: str) -> bool:
    """判断斜杠两侧是否都像完整片名，避免拆坏 ``Fate/stay night``。"""
    text = normalize_release_text(value, strip_chars=" ._-·/／")
    if not text:
        return False
    east_asian_chars = re.findall(
        r"[\u3040-\u30ff\u31f0-\u31ff\u3400-\u9fff"
        r"\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]",
        text,
    )
    if len(east_asian_chars) >= 3:
        return True
    latin_words = re.findall(r"[A-Za-z0-9]+(?:['’][A-Za-z0-9]+)?", text)
    latin_length = sum(len(re.sub(r"[^A-Za-z0-9]", "", word)) for word in latin_words)
    return len(latin_words) >= 2 and latin_length >= 6


def _split_title_variants(title: str) -> list[str]:
    title = re.sub(r"\s+", " ", (title or "")).strip()
    if not title:
        return []
    # 保留整段来源标题；拆出的别名仍由候选的官方标题/别名共同核验。
    delimited_parts = [
        re.sub(r"\s+", " ", part).strip()
        for part in _EXPLICIT_TITLE_SEPARATOR.split(title)
        if part.strip()
    ]
    explicit_parts: list[str] = []
    for part in delimited_parts or [title]:
        slash_parts = [
            re.sub(r"\s+", " ", item).strip()
            for item in re.split(r"[/／]", part)
            if item.strip()
        ]
        if 2 <= len(slash_parts) <= 4 and all(
            _is_informative_slash_title_part(item) for item in slash_parts
        ):
            explicit_parts.extend(slash_parts)
        else:
            explicit_parts.append(part)
    variants: list[str] = [title, *delimited_parts, *explicit_parts]
    for part in explicit_parts or [title]:
        cjk = " ".join(re.findall(r"[\u3400-\u9fff]+", part))
        # 日文混合标题不能再拆出单个汉字变体（如“僕”）；否则它会与大量
        # 无关日文作品形成假精确匹配。完整日文标题本身已经在首个变体中。
        if re.search(r"[\u3040-\u30ff\u31f0-\u31ff]", part):
            cjk = ""
        latin = " ".join(re.findall(r"[A-Za-z0-9]+(?:['’][A-Za-z0-9]+)?", part))
        # 中日韩标题后的季名片段（如 “2nd Attack”）不是独立英文片名；
        # 单独搜索会把它误命中 Art Attack 等无关条目。
        latin_key = re.sub(r"[^A-Za-z0-9]", "", latin)
        latin_alpha_words = re.findall(r"[A-Za-z]+", latin)
        numeric_roman_only = bool(
            re.search(r"\d", latin)
            and latin_alpha_words
            and all(
                re.fullmatch(r"(?i)[ivxlcdm]+", word)
                for word in latin_alpha_words
            )
        )
        if numeric_roman_only or (
            cjk
            and (
                re.fullmatch(r"(?i)\d{1,2}(?:st|nd|rd|th)\s+[^\s]+", latin)
                or latin_key.isdigit()
                or len(latin_key) < 3
            )
        ):
            latin = ""
        variants.extend((cjk, latin))
    return _unique_text(variants)
