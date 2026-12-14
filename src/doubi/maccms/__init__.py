"""doubi.maccms — MacCMS 影视聚合核心（BeyondTV 基础功能移植）。

平台无关、引擎无关：搜索 / 详情 / 豆瓣发现 / 源管理，四端（GUI / CLI /
REST / MCP）共享。下载走既有 :class:`~doubi.core.pipeline.DownloadPipeline`
（m3u8 / mp4 直链由对应引擎自动接管）。
"""

from __future__ import annotations

from .catalog import (
    DEFAULT_DOUBAN_TAGS,
    Episode,
    VodItem,
    clean_text,
    dedupe_by_title,
    extract_html_episodes,
    html_detail_to_vod,
    normalize_title_key,
    normalize_vod,
    sanitize_douban_subject,
)
from .client import (
    douban_subjects,
    douban_tags,
    fetch_detail,
    friendly_error,
    is_direct_media_url,
    resolve_media_url,
    search_all,
    search_source,
)
from .media import build_episode_item, build_vod_container, ensure_resolvable
from .sources import (
    BUILTIN_SOURCES,
    MaccmsSource,
    SourceStore,
    allowed_url,
    build_url,
    default_store,
    default_store_path,
    source_id,
)

__all__ = [
    # catalog
    "DEFAULT_DOUBAN_TAGS", "Episode", "VodItem", "clean_text",
    "dedupe_by_title", "extract_html_episodes", "html_detail_to_vod",
    "normalize_title_key", "normalize_vod", "sanitize_douban_subject",
    # client
    "douban_subjects", "douban_tags", "fetch_detail", "friendly_error",
    "is_direct_media_url", "resolve_media_url", "search_all", "search_source",
    # sources
    "BUILTIN_SOURCES", "MaccmsSource", "SourceStore", "allowed_url",
    "build_url", "default_store", "default_store_path", "source_id",
    # media（下载桥接）
    "build_episode_item", "build_vod_container", "ensure_resolvable",
]
