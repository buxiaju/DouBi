"""抖音签名下载引擎。

为什么需要它
------------

yt-dlp 的 ``DouyinIE`` 用**未签名**的
``/aweme/v1/web/aweme/detail/?aweme_id=...`` 拿元数据，抖音 Argus 风控插件
直接回 ``403 Blocked by ArgusSecurityPlugin Uifid Not Found``，yt-dlp 随后
抛出**误导性**报错 ``Fresh cookies (not necessarily logged in) are needed``
（实测：cookie 齐全且未过期，坏的是「请求没带 uifid + 签名」）。

详见 :mod:`doubi.platforms.douyin.playurl` 的模块 docstring——那里有
完整的两道门实测矩阵。

所以抖音下载改走本仓自带的签名管线：

1. :meth:`DouyinWebAPI.get_video_detail` 拿签名 aweme detail；
2. :func:`doubi.platforms.douyin.playurl.select_renditions` 按
   ``options.max_quality`` 选出清晰度档位；
3. 把 CDN 直链交给 :class:`~doubi.engines.direct_http.DirectHttpEngine`
   下载（带抖音要求的 ``Referer`` 头）。

设计取舍
--------

* **在下载期解析直链，而不是解析期**：CDN 直链有 TTL，解析期拿到、几小时
  后再下载就过期了。解析期解析的另一个坏处是 ``source_url`` 会被改写成
  CDN 地址——manifest / 去重 / 重试全都依赖它是抖音页面 URL。
* **一套实现覆盖全部抖音下载入口**：单条链接、搜索结果、热榜、用户主页、
  合集子项——它们产出的 ``source_url`` 都是 ``/video/{aweme_id}`` 形态，
  所以引擎只看 ``source_url`` 就能统一接管，不需要在每个入口各改一遍。
* **降级链**：签名单档失败 → 换同档的其它 CDN 镜像 → 换下一档 → 最后交给
  pipeline 的默认引擎（yt-dlp）。某个 CDN host 抽风不需要重新解析签名。
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from pathlib import Path
from typing import Optional

from ..core.models import DownloadOptions, MediaItem, MediaType, Platform
from ..platforms.douyin.auth import load_cookie_file
from ..platforms.douyin.playurl import select_renditions
from ..platforms.douyin.webapi import DouyinWebAPI
from .base import Engine, EngineProgress, EngineProgressCallback
from .direct_http import DirectHttpEngine

logger = logging.getLogger("doubi.engines.douyin_signed")


#: 抖音 CDN 直链要求的 Referer。实测缺失即 403 + HTML。
DOUYIN_REFERER = "https://www.douyin.com/"

#: 浏览器 UA。CDN 对 UA 不敏感，但保持与 web 端一致更安全。
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)

_VIDEO_ID_RE = re.compile(r"/video/(\d+)")


def aweme_id_of(item: MediaItem) -> Optional[str]:
    """从 MediaItem 里取出 aweme_id。

    三个来源依次兜底：

    1. ``extra["douyin_aweme_id"]``——解析期显式存的；
    2. ``source_url`` 里的 ``/video/{id}``——所有抖音入口产出的规范形态；
    3. ``item_id`` 本身（抖音的 item_id 就是 aweme_id）。
    """
    tagged = str(item.extra.get("douyin_aweme_id") or "").strip()
    if tagged.isdigit():
        return tagged
    m = _VIDEO_ID_RE.search(item.source_url or "")
    if m:
        return m.group(1)
    candidate = str(item.item_id or "").strip()
    if candidate.isdigit():
        return candidate
    return None


class DouyinSignedEngine(Engine):
    """抖音签名直链下载引擎（替代失效的 yt-dlp DouyinIE）。"""

    name = "douyin_signed"

    def __init__(self, *, webapi: Optional[DouyinWebAPI] = None) -> None:
        self._webapi = webapi
        self._webapi_cache: dict[tuple[str, str], DouyinWebAPI] = {}
        self._direct = DirectHttpEngine()

    # ---- engine contract ------------------------------------------------

    def supports(self, item: MediaItem) -> bool:
        """只接管**单条视频**。

        * 图集（``IMAGE_ALBUM``）是另一套展开逻辑（一张张图），交给 yt-dlp；
        * 容器（合集 / 用户主页）由 pipeline 先展开成子项再下载，
          ``supports()`` 不会被问到；
        * 直播（``LIVE``）走 nm3u8dl / ffmpeg 那条路。
        """
        if item.platform is not Platform.DOUYIN:
            return False
        if item.media_type is not MediaType.VIDEO:
            return False
        if item.needs_expansion():
            return False
        return aweme_id_of(item) is not None

    async def download(
        self,
        item: MediaItem,
        options: DownloadOptions,
        *,
        on_progress: Optional[EngineProgressCallback] = None,
    ) -> bool:
        aweme_id = aweme_id_of(item)
        if not aweme_id:
            if on_progress:
                on_progress(EngineProgress(
                    fraction=0.0, message="无法从链接中解析抖音视频 ID",
                ))
            return False

        if on_progress:
            on_progress(EngineProgress(fraction=0.0, message="解析抖音直链…"))

        detail = await self._fetch_detail(aweme_id, options)
        if not detail:
            if on_progress:
                on_progress(EngineProgress(
                    fraction=0.0,
                    message=(
                        f"抖音签名请求失败（视频 {aweme_id}）："
                        "风控拦截或 cookie 失效，请重新登录抖音"
                    ),
                ))
            return False

        renditions = select_renditions(detail, options.max_quality)
        if not renditions:
            if on_progress:
                on_progress(EngineProgress(
                    fraction=0.0, message=f"抖音未返回可播放直链（{aweme_id}）",
                ))
            return False

        logger.info(
            "[douyin_signed] %s -> %d 档位 / %d 个 CDN 直链（首选 %s）",
            aweme_id, len(renditions),
            sum(len(r.urls) for r in renditions),
            renditions[0].label if renditions else "-",
        )

        headers = {
            "Referer": DOUYIN_REFERER,
            "User-Agent": BROWSER_USER_AGENT,
        }

        last_error = ""
        for rendition in renditions:
            for url in rendition.urls:
                proxy_item = replace(
                    item,
                    source_url=url,
                    extra={
                        **item.extra,
                        "is_direct_video": True,
                        "sniff_ext": "mp4",
                        "http_headers": headers,
                        "douyin_aweme_id": aweme_id,
                        "douyin_play_url": url,
                        "douyin_rendition": rendition.label,
                        # 断点流隔离：换档位时不让旧 .part 续传污染新流
                        "resume_key": (
                            f"dy_{rendition.resolution}p_{rendition.codec}"
                        ),
                    },
                )
                ok = await self._direct.download(
                    proxy_item, options, on_progress=on_progress,
                )
                if ok:
                    return True
                last_error = f"CDN 直链失败：{url[:96]}"
                logger.warning(
                    "[douyin_signed] 直链失败，换下一个 CDN：%s", url[:96],
                )

        if on_progress:
            on_progress(EngineProgress(
                fraction=0.0, message=last_error or "抖音直链下载失败",
            ))
        return False

    # ---- internals -------------------------------------------------------

    async def _fetch_detail(
        self, aweme_id: str, options: DownloadOptions,
    ) -> Optional[dict]:
        """签名取 aweme detail。

        cookie 文件优先用 ``options.cookies_file``（CLI / GUI 显式传入的），
        拿不到再回落到默认路径——用户改了 cookie 路径时不该被忽略。

        **webapi 实例按 (cookie, proxy) 复用**：``DouyinWebAPI`` 首次请求要
        做 msToken + ttwid 两个握手（各一次网络往返），不缓存的话合集批量
        下载会为**每个视频**重做一遍握手。
        """
        cookies = options.cookies_file
        if cookies is None:
            fallback = load_cookie_file()
            cookies = Path(fallback) if fallback else None
        webapi = self._webapi
        if webapi is None:
            key = (str(cookies) if cookies else "", options.proxy or "")
            webapi = self._webapi_cache.get(key)
            if webapi is None:
                webapi = DouyinWebAPI(
                    cookies_file=cookies, proxy=options.proxy,
                )
                self._webapi_cache[key] = webapi
        try:
            return await webapi.get_video_detail(aweme_id)
        except Exception:
            logger.exception("[douyin_signed] 签名请求异常 %s", aweme_id)
            return None


__all__ = ["DOUYIN_REFERER", "DouyinSignedEngine", "aweme_id_of"]
