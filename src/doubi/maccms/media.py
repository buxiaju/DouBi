"""MacCMS → DownloadPipeline 桥接。

把 :class:`~doubi.maccms.catalog.VodItem` / :class:`Episode` 转成
:class:`~doubi.core.models.MediaItem`，交给四端共用的
:class:`~doubi.core.pipeline.DownloadPipeline`：

* m3u8 集 → ``extra["is_hls"]=True`` → :class:`M3u8Engine` 自动接管
* mp4 / flv 直链 → ``extra["is_direct_video"]=True`` → :class:`DirectHttpEngine`
* 分享页地址（U酷 /share/、极速 /play/ 等非直链）→ 先
  :func:`resolve_media_url` 抓页提取真实地址，失败才原样入队

命名：``item_id`` 用 ``<源code>-<vod_id>-第N集`` 保证去重键稳定；
标题带集序号（``标题 第01集``），filename_template 渲染出人话文件名。
"""

from __future__ import annotations

import logging
from typing import Optional

from ..core.models import Author, MediaItem, MediaType, Platform
from .catalog import Episode, VodItem
from .client import resolve_media_url

logger = logging.getLogger("doubi.maccms.media")


def _platform() -> Platform:
    # 延迟取：Platform.MACMS 在 core.models 上，直接引用即可。
    return Platform.MACMS


def _is_hls(url: str) -> bool:
    lower = str(url or "").lower()
    return ".m3u8" in lower or ".m3u" in lower


def _is_direct(url: str) -> bool:
    lower = str(url or "").lower()
    for ext in (".mp4", ".flv", ".mkv", ".avi", ".webm", ".ts"):
        if ext in lower:
            return True
    return False


def _clean_filename(title: str) -> str:
    """标题里的文件名非法字符收掉（Windows 保留字符集）。"""
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in bad else ch for ch in str(title or "")).strip().rstrip(".")
    return cleaned or "未命名"


def build_episode_item(movie: VodItem, ep: Episode, index: int,
                       *, source_url: Optional[str] = None) -> MediaItem:
    """单集 → MediaItem（不经网络——URL 已在手，只做桥接）。"""
    url = source_url or ep.url
    extra: dict[str, object] = {
        "maccms": True,
        "maccms_vod_id": movie.id,
        "maccms_source": movie.source,
        "episode_line": ep.line,
        "is_hls": _is_hls(url),
        "is_direct_video": _is_direct(url),
    }
    return MediaItem(
        platform=Platform.MACMS,
        item_id=f"{movie.source_code or movie.source}-{movie.id.split(':')[-1]}-EP{index:02d}",
        title=f"{_clean_filename(movie.title)} 第{index:02d}集",
        author=Author(name=movie.source),
        cover_url=movie.poster or None,
        media_type=MediaType.VIDEO,
        source_url=url,
        extra=extra,
    )


def build_vod_container(movie: VodItem) -> MediaItem:
    """整部影片 → 容器 MediaItem（children = 各集）。"""
    children = [
        build_episode_item(movie, ep, i + 1)
        for i, ep in enumerate(movie.episodes)
    ]
    return MediaItem(
        platform=Platform.MACMS,
        item_id=movie.id,
        title=_clean_filename(movie.title),
        author=Author(name=movie.source),
        cover_url=movie.poster or None,
        media_type=MediaType.COLLECTION,
        source_url=f"maccms:{movie.id}",
        children=children,
        extra={
            "maccms": True,
            "maccms_vod_id": movie.id,
            "remarks": movie.remarks,
            "episode_count": len(children),
        },
    )


async def ensure_resolvable(item: MediaItem) -> MediaItem:
    """分享页地址 → 真实媒体直链（原地解析，永不抛异常）。

    只对**非直链**的 http(s) URL 生效；直链原样返回。解析成功时
    同步更新 ``extra`` 的 is_hls / is_direct_video 标记，保证引擎
    路由正确。
    """
    url = item.source_url
    if not url or not url.lower().startswith(("http://", "https://")):
        return item
    from .client import is_direct_media_url

    if is_direct_media_url(url):
        return item
    result = await resolve_media_url(url)
    resolved = result.get("resolved") and result.get("url")
    if resolved and resolved != url:
        logger.info("maccms 分享页已解析: %s -> %s", url, resolved)
        item.source_url = resolved
        item.extra["is_hls"] = _is_hls(resolved)
        item.extra["is_direct_video"] = _is_direct(resolved)
        item.extra["resolved_from"] = url
    return item


__all__ = [
    "build_episode_item",
    "build_vod_container",
    "ensure_resolvable",
]
