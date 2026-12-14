"""Core data models — platform- and engine-agnostic.

These types are the lingua franca between platform adapters, the
pipeline, engines, and any UI surface (CLI / GUI / REST / MCP).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .pipeline import ProgressEvent


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Platform(str, Enum):
    """Identifier for a supported platform."""

    DOUYIN = "douyin"
    BILIBILI = "bilibili"
    YOUTUBE = "youtube"
    TIKTOK = "tiktok"
    XIAOHONGSHU = "xiaohongshu"
    WEIBO = "weibo"
    #: MacCMS 影视聚合（BeyondTV 移植）：影视页搜索/热门的下载任务。
    #: 直链 m3u8/mp4 由 m3u8 / direct_http 引擎接管，本平台适配器
    #: 只负责解析采集站详情页 URL。
    MACMS = "maccms"
    #: 把任意 URL 丢给 yt-dlp 自身 extractor，覆盖 yt-dlp 内置的 1800+ 站点
    #: （Twitter / Instagram / Vimeo / Reddit / Vimeo / Pixiv / AcFun / 虎牙
    #: / 斗鱼 / 网易云 / QQ 音乐 / 喜马拉雅 / 央视频 / …）。priority=-1 让
    #: 具体平台（douyin / bilibili / youtube）优先匹配——它们拿到的元数据
    #: 通常更丰富（自家 API 拿 B 站弹幕 / 抖音合集列表等 yt-dlp 没有的信息）。
    #: 解析失败时返回 None，由 generic 嗅探接管（再下一层兜底）。
    YT_DLP_GENERIC = "ytdlp"
    #: 任意 URL 的最后兜底：headless Chromium 嗅探页面里的视频直链。
    #: 见 docs/superpowers/specs/2026-08-25-generic-sniffer-design.md。
    #: priority=-2 表示「能走到这一步的 URL，ytdlp_generic 也搞不定」——
    #: 多半是国产 HLS / 自建 CMS 等 yt-dlp 没有专用 extractor 的站点。
    GENERIC = "generic"
    UNKNOWN = "unknown"

    @classmethod
    def from_str(cls, value: str) -> Platform:
        if not value:
            return cls.UNKNOWN
        v = value.strip().lower()
        for member in cls:
            if member.value == v:
                return member
        return cls.UNKNOWN


class MediaType(str, Enum):
    """Logical media category. Each platform maps its native types to one of these."""

    VIDEO = "video"
    IMAGE_ALBUM = "image_album"
    AUDIO = "audio"
    LIVE = "live"
    LIVE_REPLAY = "live_replay"
    BANGUMI = "bangumi"          # 番剧
    COURSE = "course"            # 课程
    FAVLIST = "favlist"          # 收藏夹
    MIX = "mix"                  # 合集
    MUSIC = "music"              # 音乐原声
    USER = "user"                # 用户主页（容器）
    COLLECTION = "collection"    # 通用容器


#: Media types that the pipeline must *expand* even while ``children`` is
#: still empty. ``MediaItem.is_container()`` only checks ``children``, but
#: MIX / USER containers are deliberately parsed **without** children (the
#: children arrive from ``adapter.expand()``, not ``adapter.parse()``), so
#: "should this item go through expansion" is a strictly different question
#: than "does this item have children".
#:
#: This used to be spelled out as ``item.media_type in (MediaType.USER,
#: MediaType.MIX)`` at three separate call sites in ``core.pipeline`` --
#: each new container-flavored media type silently required editing all
#: three. Keep every consumer pointed at :meth:`MediaItem.needs_expansion`
#: so the rule lives in exactly one place.
CONTAINER_MEDIA_TYPES: tuple[MediaType, ...] = (MediaType.USER, MediaType.MIX)


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


@dataclass
class Author:
    """A piece of content's creator / uploader."""

    id: str = ""
    name: str = ""
    avatar_url: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Stream:
    """A single downloadable media stream (video track / audio track / image)."""

    stream_id: str                       # unique within a MediaItem
    kind: str                            # "video" | "audio" | "image" | "subtitle" | ...
    quality: str = "best"                # human-readable: "1080p" | "lossless" | "original"
    codec: Optional[str] = None          # "h264" | "hevc" | "av1" | "aac" | "opus" | ...
    bitrate: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    filesize: Optional[int] = None
    container: str = "mp4"               # output container hint
    url: Optional[str] = None            # direct URL if engine provides one
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class MediaItem:
    """A unit of work for the pipeline.

    A MediaItem may represent a single video, a note, an album, a live
    room, OR a container (user / favlist / mix / collection) holding
    children. Callers should check :meth:`is_container` and recurse into
    :attr:`children` when present.
    """

    platform: Platform
    item_id: str                                  # aweme_id / bvid / epid / mix_id ...
    title: str
    author: Author = field(default_factory=Author)
    cover_url: Optional[str] = None
    duration: Optional[float] = None              # seconds
    publish_time: Optional[datetime] = None
    media_type: MediaType = MediaType.VIDEO
    source_url: str = ""                          # the original URL the user gave us
    streams: list[Stream] = field(default_factory=list)
    children: list[MediaItem] = field(default_factory=list)  # populated for containers
    extra: dict[str, Any] = field(default_factory=dict)

    #: Pre-rendered filename template (without extension). If set, the
    #: engine uses this as the basename instead of ``options.filename_template``.
    #: The pipeline sets this right before download so per-item metadata
    #: (title / author / date) is honored.
    output_template: Optional[str] = None

    def is_container(self) -> bool:
        return bool(self.children)

    def needs_expansion(self) -> bool:
        """True if this item must be expanded before it can be downloaded.

        Unifies the two container criteria that used to be checked
        separately (and inconsistently) at pipeline call sites:

        * ``is_container()`` -- children already attached (favlist,
          collection, B 站 section / episode containers parsed eagerly);
        * ``media_type in CONTAINER_MEDIA_TYPES`` -- a container whose
          children are *not* attached yet (抖音 MIX / USER arrive from
          ``adapter.expand()``, not ``parse()``).

        The pipeline refuses to download anything for which this returns
        ``True``; it routes such items to :meth:`PlatformAdapter.expand`
        instead. See :data:`CONTAINER_MEDIA_TYPES` for why this cannot
        simply be ``is_container()``.
        """
        return bool(self.children) or self.media_type in CONTAINER_MEDIA_TYPES

    def total_duration(self) -> Optional[float]:
        if not self.is_container():
            return self.duration
        subs = [c.total_duration() for c in self.children]
        subs = [d for d in subs if d is not None]
        return sum(subs) if subs else None


@dataclass
class DownloadOptions:
    """User-facing download configuration.

    This is the normalized options bag passed from UI / CLI / REST down
    to the engine. Each field is engine-portable; engine-specific
    knobs live in :attr:`extra`.
    """

    #: Top-level directory under which all downloads are placed.
    #: (M4: renamed from ``output_dir`` for clarity — ``output_dir``
    #: is now the *per-item* computed directory returned by
    #: :func:`doubi.core.storage.file_layout.resolve_item_dir`.)
    output_root: Path = Path("./Downloaded")
    #: Directory layout template (relative to ``output_root``). Tokens:
    #: ``{platform} {author} {author_id} {media_type} {date} {title} {item_id}``.
    output_dir_template: str = "{platform}/{author}/{media_type}"
    #: Per-item filename template (without extension). Tokens:
    #: ``{title} {item_id} {author} {date} {platform} {quality} {index}``.
    filename_template: str = "{title}_{item_id}"
    container: str = "mp4"                        # "mp4" | "mkv"
    max_quality: str = "best"                     # "8k" | "4k" | "1080p" | "best"
    format_id: Optional[str] = None               # engine-native format selector

    write_thumbnail: bool = False
    write_metadata_json: bool = False
    write_nfo: bool = False
    write_danmaku: bool = False
    write_subtitles: bool = False

    concurrent_fragments: int = 4
    rate_limit: Optional[str] = None              # e.g. "5M"
    proxy: Optional[str] = None
    cookies_file: Optional[Path] = None
    user_agent: Optional[str] = None

    #: 分段下载（章节）：``None`` 下载完整视频；否则是一个时间段表达式，
    #: 如 ``"1:00-2:30"`` 或逗号分隔多段 ``"0:10-0:20,3:00-3:30"``。
    #: 时间戳支持 ``SS`` / ``MM:SS`` / ``HH:MM:SS``。只有 yt-dlp 引擎
    #: 支持（走 ``download_ranges``）；分段引擎（m3u8 等）遇到该字段
    #: 记 warning 后忽略。不是 AppConfig 字段——它是每次任务的临时
    #: 选择，只从弹窗 / REST overrides 进入 DownloadOptions。
    download_sections: Optional[str] = None

    #: Resume partially downloaded files instead of restarting them
    #: (yt-dlp ``continuedl``). Also keeps ``.part`` / ``.ytdl``
    #: stragglers out of the intermediate cleanup, since deleting them
    #: is exactly what makes a resume impossible.
    resume: bool = True
    #: 重复下载策略（当 DB 里已有同一 platform+item_id 记录时）：
    #: ``"skip"``       — 跳过，返回成功（默认，历史行为）
    #: ``"redownload"`` — 忽略已有记录，重新下载
    #: ``"ask"``        — 交给上层（GUI 弹窗 / CLI 提示）决定
    #: ``ask`` 模式下 pipeline 不自行决定，而是通过 ``on_progress``
    #: 发一个 ``phase="duplicate"`` 事件，等上层调用 ``download_item``
    #: 或取消。CLI / REST 默认 ``skip``，GUI 可以设成 ``ask``。
    duplicate_policy: str = "skip"
    #: Cooperative cancellation probe. Called periodically from the
    #: engine's download loop; returning ``True`` aborts the transfer.
    #:
    #: This rides on the options bag rather than on
    #: :meth:`doubi.engines.base.Engine.download`'s signature on
    #: purpose — the engine runs in a worker thread (``asyncio.to_thread``),
    #: so ``Task.cancel()`` can never interrupt it, and widening the ABC
    #: signature would break every existing engine implementation.
    cancel_check: Optional[Callable[[], bool]] = None

    #: SQLite database path. Set to ``None`` to disable DB-based dedup.
    database: Optional[Path] = None
    #: Path to the JSONL manifest (relative or absolute). Set to ``None`` to skip.
    manifest: Optional[Path] = None

    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Job tracking
# ---------------------------------------------------------------------------


@dataclass
class DownloadJob:
    """A batch of MediaItems to be processed together."""

    job_id: str
    items: list[MediaItem] = field(default_factory=list)
    options: Optional[DownloadOptions] = None

    status: str = "pending"          # pending | running | completed | failed | cancelled
    progress: float = 0.0            # 0.0 - 1.0
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None

    # Real outcome tallies, filled in by DownloadPipeline.process_batch.
    # They start at 0 and only ever describe items that actually finished,
    # so a still-running job reports 0/0 rather than an optimistic guess.
    succeeded: int = 0
    failed: int = 0
    #: 失败子项的 ``(platform, item_id, source_url)`` 列表，供 REST / GUI
    #: 做子项级重试。只在 ``process_batch`` 里填充；单条下载的 job 留空。
    failed_items: list[tuple[str, str, str]] = field(default_factory=list)

    def total_count(self) -> int:
        return len(self.items)

    def completed_count(self) -> int:
        """Items that finished successfully (a DB-dedup skip counts as one)."""
        return self.succeeded

    def failed_count(self) -> int:
        """Items whose download returned False or raised."""
        return self.failed


# ---------------------------------------------------------------------------
# Progress callback type — kept as a string alias to avoid runtime cycles
# ---------------------------------------------------------------------------


#: Signature: (event: ProgressEvent) -> None
ProgressCallback = Callable[["ProgressEvent"], None]
