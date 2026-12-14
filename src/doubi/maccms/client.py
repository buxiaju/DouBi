"""MacCMS 网络客户端 — 聚合搜索 / 详情 / 豆瓣发现 / 分享页解析。

协议移植自 BeyondTV ``server/routes.js`` + ``lib/upstream.js`` +
``lib/mediaResolve.js``，HTTP 栈换成本项目统一的 httpx（异步）。

安全边界（沿用 BeyondTV 的既有约定）：

* 只回传解析出的媒体地址，不做任意 URL 内容转发；
* 分享页解析拒绝 localhost / 内网 / 链路本地地址（SSRF 防护）；
* 响应截断到 300KB，只提取 m3u8 / mp4 地址。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional
from urllib.parse import quote, urljoin, urlsplit

from .catalog import (
    DEFAULT_DOUBAN_TAGS,
    VodItem,
    html_detail_to_vod,
    normalize_vod,
    sanitize_douban_subject,
)
from .sources import (
    DETAIL_TIMEOUT,
    DOUBAN_BASE,
    DOUBAN_HEADERS,
    LEGACY_HEADERS,
    SEARCH_RESULT_CAP,
    SEARCH_TIMEOUT,
    MaccmsSource,
    SourceStore,
    build_url,
    default_store,
)

logger = logging.getLogger("doubi.maccms.client")

_MAX_PAGE_BYTES = 300_000
_DIRECT_MEDIA_RE = re.compile(r"\.(m3u8|mp4|flv|ts|m4s|webm)([?#]|$)", re.IGNORECASE)
_RESOLVE_CACHE_TTL = 10 * 60
_RESOLVE_NEG_TTL = 2 * 60


def friendly_error(message: str) -> str:
    """把网络异常翻成人话（与 BeyondTV 同语义）。"""
    text = str(message or "未知错误")
    if "fetch failed" in text.lower() or "connect" in text.lower():
        return "网络连接失败"
    if "timed out" in text.lower() or "timeout" in text.lower():
        return "请求超时"
    m = re.search(r"HTTP (\d{3})", text)
    if m:
        code = int(m.group(1))
        if code == 403:
            return "源拒绝访问 (HTTP 403)"
        if code == 404:
            return "接口不存在 (HTTP 404)"
        if code >= 500:
            return f"源服务异常 (HTTP {code})"
        return f"源返回异常 (HTTP {code})"
    if "not valid JSON" in text or "有效 JSON" in text:
        return "响应格式异常"
    return text


# ---- 底层 HTTP ------------------------------------------------------------


async def _fetch_text(url: str, *, timeout: float, headers: dict[str, str]) -> str:
    import httpx

    async with httpx.AsyncClient(
        timeout=timeout, headers=headers, follow_redirects=True, verify=False,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text[:_MAX_PAGE_BYTES]


async def fetch_json(url: str, *, timeout: float = 12.0,
                     headers: Optional[dict[str, str]] = None) -> Any:
    import json

    text = await _fetch_text(url, timeout=timeout, headers=headers or LEGACY_HEADERS)
    try:
        return json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError as exc:
        raise ValueError("上游返回的不是有效 JSON") from exc


async def fetch_douban_json(target: str) -> Any:
    """豆瓣接口：直连失败回退 allorigins 镜像（与 BeyondTV 一致）。"""
    try:
        return await fetch_json(target, timeout=10.0, headers=DOUBAN_HEADERS)
    except Exception:
        mirror = f"https://api.allorigins.win/get?url={quote(target, safe='')}"
        data = await fetch_json(mirror, timeout=15.0, headers={"Accept": "application/json"})
        contents = data.get("contents") if isinstance(data, dict) else None
        if not contents:
            raise
        import json

        return json.loads(contents)


# ---- 聚合搜索 -------------------------------------------------------------


async def search_source(source: MaccmsSource, keyword: str,
                        *, timeout: float = SEARCH_TIMEOUT) -> list[VodItem]:
    """单源搜索。失败抛异常——聚合层统一隔离。"""
    target = build_url(source.url, {"ac": "videolist", "wd": keyword})
    data = await fetch_json(target, timeout=timeout, headers=LEGACY_HEADERS)
    items = data.get("list") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    results: list[VodItem] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        movie = normalize_vod(raw, source.name)
        if movie is None:
            continue
        movie.source_code = source.code
        movie.source_id = source.id
        movie.detail_mode = source.detail_mode
        movie.detail_base = source.detail_base
        results.append(movie)
    return results


async def search_all(keyword: str, *, store: Optional[SourceStore] = None) -> dict[str, Any]:
    """聚合搜索：并行请求所有启用源，跨源去重，隔离单源失败。

    返回 ``{"results": [...], "errors": [...], "searched": n, "skipped": n}``。
    """
    import asyncio

    st = store or default_store()
    keyword = str(keyword or "").strip()[:80]
    if not keyword:
        return {"results": [], "errors": [], "searched": 0, "skipped": 0}

    online = st.enabled_sources()
    skipped = st.skipped_sources()
    cache_key = f"search|{keyword}|{','.join(s.id for s in online)}"
    cached = st.get_cached(cache_key)
    if cached is not None:
        return dict(cached, cached=True)  # type: ignore[arg-type]

    async def _one(source: MaccmsSource):
        try:
            movies = await search_source(source, keyword)
        except Exception as exc:  # noqa: BLE001 — 单源失败必须隔离
            st.record_failure(source.name)
            return source, None, f"{source.name}：{friendly_error(str(exc))}"
        st.record_success(source.name)
        return source, movies, None

    outcomes = await asyncio.gather(*(_one(s) for s in online))

    from .catalog import dedupe_by_title

    all_movies: list[VodItem] = []
    errors: list[str] = []
    for _source, movies, error in outcomes:
        if movies is not None:
            all_movies.extend(movies)
            for m in movies:
                st.cache_detail(m)
        if error:
            errors.append(error)

    results = dedupe_by_title(all_movies)
    results.sort(key=lambda m: m.title)
    results = results[:SEARCH_RESULT_CAP]
    payload = {
        "results": results,
        "errors": errors,
        "searched": len(online),
        "skipped": len(skipped),
        "cached": False,
    }
    st.set_cached(cache_key, payload)
    return payload


# ---- 详情 -----------------------------------------------------------


async def fetch_detail(vod_id: str, *, store: Optional[SourceStore] = None) -> VodItem:
    """取影片详情（含选集）。解析顺序：

    1. 搜索阶段缓存的详情（有集数直接用，毫秒级返回）；
    2. JSON 详情 ``ac=videolist&ids=`` → 失败回退 ``ac=detail&ids=``；
    3. HTML 详情页（``detail_mode=html`` 或 JSON 拿不到集数时）；
    4. 跨源兜底：按片名在其他启用源找一个带播放地址的版本。
    """

    st = store or default_store()
    fallback = st.get_detail(vod_id)
    if fallback is not None and fallback.episodes:
        return fallback
    if not vod_id.startswith("vod:") or fallback is None:
        raise ValueError("请先从影视页搜索后再获取详情。")
    raw_id = vod_id.split(":")[-1]
    if not re.fullmatch(r"[\w-]+", raw_id):
        raise ValueError("无效的视频 ID。")
    source = st.get(fallback.source_id) if fallback.source_id else None
    if source is None and fallback.source:
        source = next((s for s in st.all_sources() if s.name == fallback.source), None)
    if source is None:
        raise ValueError("该影片的内容源已不存在，请重新搜索。")

    async def try_json() -> Optional[VodItem]:
        for ac in ("videolist", "detail"):
            try:
                target = build_url(source.url, {"ac": ac, "ids": raw_id})
                data = await fetch_json(target, timeout=DETAIL_TIMEOUT, headers=LEGACY_HEADERS)
                lst = data.get("list") if isinstance(data, dict) else None
                movie = normalize_vod(lst[0] if isinstance(lst, list) and lst else None, source.name)
                if movie is not None and movie.episodes:
                    movie.source_code = source.code
                    movie.source_id = source.id
                    movie.detail_mode = "json"
                    movie.detail_base = source.detail_base
                    if not movie.poster:
                        movie.poster = fallback.poster
                    return movie
            except Exception:  # noqa: BLE001 — 换下一个详情端点
                continue
        return None

    async def try_html() -> Optional[VodItem]:
        if not source.detail_base:
            return None
        try:
            target = urljoin(source.detail_base, source.detail_path.replace("{id}", raw_id))
            text = await _fetch_text(target, timeout=DETAIL_TIMEOUT,
                                     headers={**LEGACY_HEADERS, "Accept": "text/html"})
            movie = html_detail_to_vod(text, source.name, source.code, fallback)
            if movie.episodes:
                movie.source_id = source.id
                return movie
        except Exception:  # noqa: BLE001
            pass
        return None

    movie = None
    if source.detail_mode == "html":
        movie = await try_html() or await try_json()
    else:
        movie = await try_json() or await try_html()
    if movie is None or not movie.episodes:
        alt = await _find_playable_elsewhere(fallback.title, source.id, st)
        if alt is not None:
            movie = alt
    if movie is None or not movie.episodes:
        raise ValueError("内容详情为空，且未解析到播放地址。")
    st.cache_detail(movie)
    return movie


async def _find_playable_elsewhere(title: str, exclude_id: str,
                                   st: SourceStore) -> Optional[VodItem]:
    """跨源兜底：其他启用源里找一个带播放地址的同名影片。"""
    import asyncio

    q = str(title or "").strip()
    if not q:
        return None
    others = [s for s in st.enabled_sources() if s.id != exclude_id][:8]
    if not others:
        return None

    async def _one(source: MaccmsSource) -> Optional[VodItem]:
        try:
            target = build_url(source.url, {"ac": "videolist", "wd": q})
            data = await fetch_json(target, timeout=DETAIL_TIMEOUT, headers=LEGACY_HEADERS)
            lst = data.get("list") if isinstance(data, dict) else None
            if not isinstance(lst, list):
                return None
            for raw in lst:
                if not isinstance(raw, dict):
                    continue
                movie = normalize_vod(raw, source.name)
                if movie is not None and movie.episodes:
                    movie.source_code = source.code
                    movie.source_id = source.id
                    movie.detail_mode = source.detail_mode
                    movie.detail_base = source.detail_base
                    return movie
        except Exception:  # noqa: BLE001
            return None
        return None

    for coro in asyncio.as_completed([_one(s) for s in others]):
        found = await coro
        if found is not None:
            return found
    return None


# ---- 豆瓣发现 -------------------------------------------------------


async def douban_tags(kind: str = "movie", *,
                      store: Optional[SourceStore] = None) -> dict[str, Any]:
    """豆瓣热门标签。``kind``: "movie" | "tv"。失败返回默认标签。"""
    st = store or default_store()
    kind = "tv" if kind == "tv" else "movie"
    cache_key = f"tags|{kind}"
    cached = st.get_cached(cache_key)
    if cached is not None:
        return dict(cached, cached=True)  # type: ignore[arg-type]
    target = build_url(f"{DOUBAN_BASE}/j/search_tags", {"type": kind})
    try:
        data = await fetch_douban_json(target)
        tags = data.get("tags") if isinstance(data, dict) else None
        clean = [t for t in (sanitize_tag(x) for x in (tags or [])) if t][:30]
        payload = {"type": kind, "tags": clean or DEFAULT_DOUBAN_TAGS,
                   "fallback": not clean}
    except Exception:  # noqa: BLE001 — 豆瓣挂了给默认标签
        return {"type": kind, "tags": DEFAULT_DOUBAN_TAGS, "fallback": True,
                "cached": False, "notice": "豆瓣标签暂时不可用，已显示常用分类。"}
    st.set_cached(cache_key, payload)
    return payload


def sanitize_tag(value: Any) -> str:
    from .catalog import clean_text

    return clean_text(value, 20)


async def douban_subjects(kind: str = "movie", tag: str = "热门",
                          *, page_start: int = 0, page_limit: int = 16,
                          store: Optional[SourceStore] = None) -> dict[str, Any]:
    """豆瓣热门条目。空结果 / 失败不写缓存（避免长时间空页）。"""
    st = store or default_store()
    kind = "tv" if kind == "tv" else "movie"
    tag = str(tag or "热门").strip()[:40]
    page_start = max(0, min(int(page_start or 0), 150))
    page_limit = max(1, min(int(page_limit or 16), 50))
    cache_key = f"subjects|{kind}|{tag}|{page_start}|{page_limit}"
    cached = st.get_cached(cache_key)
    if cached is not None:
        return dict(cached, cached=True)  # type: ignore[arg-type]
    target = build_url(f"{DOUBAN_BASE}/j/search_subjects", {
        "type": kind, "tag": tag, "sort": "recommend",
        "page_limit": str(page_limit), "page_start": str(page_start),
    })
    try:
        data = await fetch_douban_json(target)
        raw = data.get("subjects") if isinstance(data, dict) else None
        subjects = [s for s in (sanitize_douban_subject(x) for x in (raw or [])) if s]
    except Exception as exc:  # noqa: BLE001
        return {"type": kind, "tag": tag, "page_start": page_start,
                "page_limit": page_limit, "subjects": [], "fallback": True,
                "cached": False, "error": f"豆瓣接口暂时不可用：{friendly_error(str(exc))}"}
    payload = {"type": kind, "tag": tag, "page_start": page_start,
               "page_limit": page_limit, "subjects": subjects[:page_limit],
               "fallback": False}
    if subjects:
        st.set_cached(cache_key, payload)
    return payload


# ---- 分享页媒体解析 ---------------------------------------------------


def is_direct_media_url(url: str) -> bool:
    return bool(_DIRECT_MEDIA_RE.search(str(url or "")))


def _is_blocked_host(hostname: str) -> bool:
    h = str(hostname or "").lower().strip("[]")
    return (
        h == "localhost" or h.endswith(".localhost") or h.endswith(".local")
        or h.endswith(".internal") or h == "::1" or h == "0.0.0.0"
        or h.startswith("0.") or h.startswith("127.") or h.startswith("10.")
        or h.startswith("192.168.") or h.startswith("169.254.")
        or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", h) is not None
    )


_M3U8_ABS_RE = re.compile(r"https?://[^\s\"'<>\\]+?\.m3u8(?:\?[^\s\"'<>\\]*)?", re.IGNORECASE)
_M3U8_REL_RE = re.compile(r"['\"](/[^'\"\s]+?\.m3u8(?:\?[^'\"\s]*)?)['\"]", re.IGNORECASE)
_MP4_ABS_RE = re.compile(r"https?://[^\s\"'<>\\]+?\.mp4(?:\?[^\s\"'<>\\]*)?", re.IGNORECASE)
_MP4_REL_RE = re.compile(r"['\"](/[^'\"\s]+?\.mp4(?:\?[^'\"\s]*)?)['\"]", re.IGNORECASE)


def extract_media_url(html: str, base_url: str) -> Optional[str]:
    """从分享页 HTML 提取真实媒体地址；优先 m3u8，其次 mp4；
    相对地址按分享页 URL 补全。提取不到返回 None。"""
    text = str(html or "")
    if not text:
        return None
    for pattern in (_M3U8_ABS_RE, _M3U8_REL_RE, _MP4_ABS_RE, _MP4_REL_RE):
        match = pattern.search(text)
        if not match:
            continue
        raw = match.group(0).strip("'\"")
        try:
            return urljoin(base_url, raw)
        except ValueError:
            return None
    return None


_resolve_cache: dict[str, tuple[float, Optional[str]]] = {}


def _resolve_cache_get(key: str) -> tuple[Optional[str], bool]:
    hit = _resolve_cache.get(key)
    if not hit:
        return None, False
    ts, media = hit
    ttl = _RESOLVE_CACHE_TTL if media else _RESOLVE_NEG_TTL
    if time.monotonic() - ts > ttl:
        _resolve_cache.pop(key, None)
        return None, False
    return media, True


async def resolve_media_url(url: str, *, timeout: float = 12.0) -> dict[str, Any]:
    """解析单个播放地址：直链原样返回；分享页抓页提取。

    永不抛异常——失败返回原 URL（``resolved: False``），调用方走
    引擎的失败路径。
    """
    key = str(url or "")
    if not key:
        return {"url": "", "resolved": False}
    if is_direct_media_url(key):
        return {"url": key, "resolved": False}
    try:
        parts = urlsplit(key)
    except ValueError:
        return {"url": key, "resolved": False}
    if parts.scheme not in ("http", "https") or _is_blocked_host(parts.hostname or ""):
        return {"url": key, "resolved": False}

    cached, hit = _resolve_cache_get(key)
    if hit:
        return {"url": cached or key, "resolved": bool(cached)}

    html = ""
    try:
        html = await _fetch_text(key, timeout=timeout,
                                 headers={**LEGACY_HEADERS, "Accept": "text/html"})
    except Exception:  # noqa: BLE001 — 抓不到就原样返回
        _resolve_cache[key] = (time.monotonic(), None)
        return {"url": key, "resolved": False}

    media = extract_media_url(html, key)
    _resolve_cache[key] = (time.monotonic(), media)
    if len(_resolve_cache) > 500:
        now = time.monotonic()
        for k in [k for k, (ts, _m) in _resolve_cache.items() if now - ts > _RESOLVE_CACHE_TTL]:
            _resolve_cache.pop(k, None)
    return {"url": media or key, "resolved": bool(media)}


__all__ = [
    "search_source",
    "search_all",
    "fetch_detail",
    "douban_tags",
    "douban_subjects",
    "resolve_media_url",
    "extract_media_url",
    "is_direct_media_url",
    "friendly_error",
    "fetch_json",
    "fetch_douban_json",
]
