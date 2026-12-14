"""MacCMS 影视聚合核心 — 纯函数与数据模型（平台无关、引擎无关）。

移植自 BeyondTV（基于 LibreTV 协议迁移）``server/catalog.js`` 的语义：

* MacCMS（苹果CMS V10）采集站通用搜索协议
  ``/api.php/provide/vod/?ac=videolist&wd={query}``
* JSON 详情 ``ac=videolist&ids={id}``（失败回退 ``ac=detail&ids=``）
* HTML 详情页 ``/index.php/vod/detail/id/{id}.html`` 解析
* 跨源去重、豆瓣发现条目清洗

本模块**零网络依赖**——所有函数都是纯函数，可直接单测；
网络层在 :mod:`doubi.maccms.client`，源管理在 :mod:`doubi.maccms.sources`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Episode:
    """一集播放地址。``url`` 是 m3u8 / mp4 直链或分享页地址。"""

    title: str
    url: str
    line: str = ""


@dataclass
class VodItem:
    """一部影片（含详情与选集）。由源返回的 vod 条目归一化而来。"""

    id: str                              # ``vod:<源名>:<vod_id>``
    source: str                          # 源显示名
    title: str
    source_code: str = ""
    source_id: str = ""
    detail_mode: str = "json"            # "json" | "html"
    detail_base: str = ""
    original_title: str = ""
    year: str = ""
    rating: str = ""                     # 空串表示无评分（源常返回 0 占位）
    duration: str = ""
    region: str = ""
    director: str = ""
    cast: str = ""
    poster: str = ""
    description: str = ""
    category: str = "影视"
    genres: list[str] = field(default_factory=list)
    remarks: str = ""                    # 如 "更新至第 12 集" / "HD国语"
    episodes: list[Episode] = field(default_factory=list)

    def playable(self) -> bool:
        return bool(self.episodes)


#: HTML 标签剥离。源简介里常见 ``<p>`` / ``<br>`` 等残留。
_TAG_RE = re.compile(r"<[^>]*>")
_HTML_ENTITY_RE = re.compile(r"&[a-z]+;", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")
#: vod_play_url 的分段分隔符：多线路用 ``$$$``，同线路内多集用 ``#``，
#: 每集 ``标题$地址``。
_PLAY_SPLIT_LINE_RE = re.compile(r"\$\$\$")


def clean_text(value: Any, max_length: int = 200) -> str:
    """``None`` 安全的字符串清洗：去标签、去空白、截断。"""
    text = _TAG_RE.sub("", str(value if value is not None else "")).strip()
    return text[:max_length]


def _clean_description(item: dict[str, Any]) -> str:
    raw = _TAG_RE.sub(" ", str(item.get("vod_content") or item.get("vod_blurb") or ""))
    raw = _HTML_ENTITY_RE.sub(" ", raw)
    raw = _WS_RE.sub(" ", raw).strip()
    if not raw:
        return "此内容源未提供影片简介。"
    if len(raw) > 220:
        raw = raw[:220]
        raw = re.sub(r"\s+\S*$", "", raw) + "…"
    return raw


def normalize_vod(item: Optional[dict[str, Any]], source_name: str = "自定义源") -> Optional[VodItem]:
    """把一个源返回的 vod 条目归一化为 :class:`VodItem`。

    无 id 或无标题返回 ``None``（源数据脏是常态，调用方直接过滤）。
    选集解析优先级：显式 ``episodes`` > ``vod_play_url`` 多线路格式 >
    简介里的裸 m3u8 兜底（部分源把地址塞在简介里）。
    """
    if not item:
        return None
    vod_id = str(item.get("vod_id") or item.get("id") or "").strip()
    title = clean_text(item.get("vod_name") or item.get("name"), 160)
    if not vod_id or not title:
        return None

    episodes: list[Episode] = []
    explicit = item.get("episodes")
    if isinstance(explicit, list):
        for i, ep in enumerate(explicit):
            if not isinstance(ep, dict):
                continue
            ep_url = clean_text(ep.get("url"), 2000)
            if not ep_url:
                continue
            episodes.append(Episode(
                title=clean_text(ep.get("title") or f"第 {i + 1} 集", 120),
                url=ep_url,
            ))
    else:
        play_from = [clean_text(x, 80) for x in _PLAY_SPLIT_LINE_RE.split(str(item.get("vod_play_from") or ""))]
        play_from = [x for x in play_from if x] or ["默认线路"]
        for si, playlist in enumerate(_PLAY_SPLIT_LINE_RE.split(str(item.get("vod_play_url") or ""))):
            for i, part in enumerate(p for p in playlist.split("#") if p):
                split = part.rfind("$")
                url = clean_text(part[split + 1:] if split >= 0 else part, 2000)
                if not url.lower().startswith(("http://", "https://")):
                    continue
                label = clean_text(part[:split] if split >= 0 else f"第 {i + 1} 集", 120)
                episodes.append(Episode(title=label, url=url, line=play_from[si] if si < len(play_from) else play_from[0]))

    if not episodes and item.get("vod_content"):
        # 简介兜底：抽裸 m3u8（部分源不填 play_url 只在简介塞地址）。
        matches = re.findall(r"https?://[^\s\"'<>]+\.m3u8", str(item["vod_content"]), re.IGNORECASE)
        seen: set[str] = set()
        for url in matches:
            if url in seen:
                continue
            seen.add(url)
            episodes.append(Episode(title=f"播放地址 {len(seen)}", url=clean_text(url, 2000)))

    types = [t for t in re.split(r"[,/]", clean_text(item.get("type_name"), 80)) if t]
    year = clean_text(item.get("vod_year"), 20)
    raw_rating = clean_text(item.get("vod_score") or item.get("vod_douban_score"), 10)
    if not raw_rating or raw_rating in ("0", "0.0") or _safe_float(raw_rating) == 0.0:
        raw_rating = ""
    return VodItem(
        id=f"vod:{source_name}:{vod_id}",
        source=source_name,
        title=title,
        original_title=clean_text(item.get("vod_en"), 160),
        year=year or "未知年份",
        rating=raw_rating,
        duration=clean_text(item.get("vod_duration"), 40),
        region=clean_text(item.get("vod_area"), 40),
        director=clean_text(item.get("vod_director"), 200),
        cast=clean_text(item.get("vod_actor"), 300),
        poster=clean_text(item.get("vod_pic"), 2000),
        description=_clean_description(item),
        category=clean_text(item.get("type_name"), 80) or "影视",
        genres=types,
        remarks=clean_text(item.get("vod_remarks"), 100),
        episodes=episodes,
    )


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


#: 片名归一化键：去空格/标点/符号，便于跨源去重。
_TITLE_KEY_KEEP_RE = re.compile(r"[一-龥a-z0-9]")


def normalize_title_key(title: str = "") -> str:
    lowered = str(title).lower()
    kept = [ch for ch in lowered
            if ch not in " \t\n\r-_:：·•・.　"
            and _TITLE_KEY_KEEP_RE.match(ch)]
    return "".join(kept)


def dedupe_by_title(items: list[VodItem]) -> list[VodItem]:
    """跨源去重：同名影片只留一条，优先评分更高、集数更多的版本。"""
    best: dict[str, VodItem] = {}
    for movie in items:
        key = normalize_title_key(movie.title)
        if not key:
            continue
        existing = best.get(key)
        if existing is None:
            best[key] = movie
            continue
        r1, r2 = _safe_float(existing.rating), _safe_float(movie.rating)
        e1, e2 = len(existing.episodes), len(movie.episodes)
        if r2 > r1 or (r2 == r1 and e2 > e1):
            best[key] = movie
    return list(best.values())


#: HTML 详情页播放地址提取：非凡影视（ffzy）有专用地址形态（日期目录 +
#: hex 片段目录 + ``index.m3u8``），普通源直接抓 ``$url.m3u8`` 再兜裸链。
_FFZY_RE = re.compile(
    r"\$(https?://[^\"'\s]+?/\d{8}/\d+_[a-f0-9]+/index\.m3u8)", re.IGNORECASE
)
_PREFIXED_M3U8_RE = re.compile(r"\$(https?://[^\"'\s]+?\.m3u8)", re.IGNORECASE)
_BARE_M3U8_RE = re.compile(r"https?://[^\s\"'<>]+\.m3u8", re.IGNORECASE)


def extract_html_episodes(html: str, source_code: str = "") -> list[Episode]:
    """从 HTML 详情页提取播放地址列表（去重保序）。"""
    text = str(html or "")
    patterns = []
    if source_code == "ffzy":
        patterns.append(_FFZY_RE)
    patterns.extend([_PREFIXED_M3U8_RE, _BARE_M3U8_RE])
    urls: list[str] = []
    for pattern in patterns:
        for match in pattern.finditer(text):
            url = match.group(1) if pattern.groups else match.group(0)
            paren = url.find("(")
            if paren > 0:
                url = url[:paren]
            if url.lower().startswith(("http://", "https://")) and url not in urls:
                urls.append(url)
    return [
        Episode(title=f"播放地址 {i + 1:02d}", url=clean_text(url, 2000))
        for i, url in enumerate(urls)
    ]


_H1_RE = re.compile(r"<h1[^>]*>([^<]+)</h1>", re.IGNORECASE)
_SKETCH_RE = re.compile(
    r"<div[^>]*class=[\"']sketch[\"'][^>]*>([\s\S]*?)</div>", re.IGNORECASE
)


def html_detail_to_vod(
    html: str,
    source_name: str,
    source_code: str = "",
    fallback: Optional[VodItem] = None,
) -> VodItem:
    """HTML 详情页 → :class:`VodItem`（保留 fallback 的元数据）。"""
    text = str(html or "")
    title_match = _H1_RE.search(text)
    desc_match = _SKETCH_RE.search(text)
    base = fallback or VodItem(id=f"vod:{source_name}:html", source=source_name, title="")
    title = clean_text(title_match.group(1) if title_match else "", 160)
    description = clean_text(desc_match.group(1) if desc_match else "", 1800)
    return VodItem(
        id=base.id,
        source=source_name or base.source,
        source_code=source_code,
        detail_mode="html",
        title=title or base.title or "未命名影片",
        original_title=base.original_title,
        year=base.year,
        rating=base.rating,
        duration=base.duration,
        region=base.region,
        director=base.director,
        cast=base.cast,
        poster=base.poster,
        description=description or base.description or "此内容源未提供影片简介。",
        category=base.category,
        genres=base.genres,
        remarks=base.remarks,
        episodes=extract_html_episodes(text, source_code),
    )


def sanitize_douban_subject(item: Optional[dict[str, Any]]) -> Optional[dict[str, str]]:
    """豆瓣发现条目清洗：无标题丢弃；封面 / 豆瓣链接必须 http(s)。"""
    if not item:
        return None
    title = clean_text(item.get("title"), 160)
    if not title:
        return None
    cover = clean_text(item.get("cover"), 2000)
    url = clean_text(item.get("url"), 2000)
    return {
        "id": f"douban:{url or title}",
        "title": title,
        "poster": cover if cover.lower().startswith(("http://", "https://")) else "",
        "douban_url": url if url.lower().startswith(("http://", "https://")) else "",
        "rating": clean_text(item.get("rate"), 20) or "暂无",
        "source": "豆瓣发现",
    }


#: 豆瓣标签拉不到时的兜底清单（与 BeyondTV / LibreTV 一致）。
DEFAULT_DOUBAN_TAGS = [
    "热门", "最新", "豆瓣高分", "冷门佳片", "华语", "欧美", "韩国", "日本",
    "动作", "喜剧", "爱情", "科幻", "悬疑", "恐怖", "成长",
]


__all__ = [
    "Episode",
    "VodItem",
    "DEFAULT_DOUBAN_TAGS",
    "clean_text",
    "normalize_vod",
    "normalize_title_key",
    "dedupe_by_title",
    "extract_html_episodes",
    "html_detail_to_vod",
    "sanitize_douban_subject",
]
