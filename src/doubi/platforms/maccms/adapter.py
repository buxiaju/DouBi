"""MacCMS 平台适配器 — 把采集站详情页 URL 解析成 MediaItem 容器。

覆盖的 URL 形态（都不与 douyin / bilibili / youtube 冲突，priority=0
的安全前提是 pattern 够窄）：

* JSON 详情：``.../api.php/provide/vod/?ac=videolist&ids={id}``
  （``ac=detail`` 同理）
* HTML 详情页：``.../index.php/vod/detail/id/{id}.html``

``parse()`` 走 :func:`doubi.maccms.client.fetch_detail`，返回带
``children``（各集直链）的容器——pipeline 展开后逐集交给
m3u8 / direct_http 引擎。源数据失败返回 ``None``（适配器契约：
数据级失败不抛）。

影视页（GUI）不经过本适配器——它手里已有归一化的 VodItem，直接
用 :mod:`doubi.maccms.media` 的桥接函数构造 MediaItem；本适配器
服务的是「粘贴 URL 解析」入口（解析页 / CLI / REST）。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from ...core.models import MediaItem, Platform
from ...maccms.client import fetch_detail
from ...maccms.media import build_vod_container
from ..base import PlatformAdapter

logger = logging.getLogger("doubi.platforms.maccms")

#: MacCMS 详情 URL（JSON ids / HTML 详情页）。
_JSON_DETAIL_RE = re.compile(r"/api\.php/provide/vod/.*[?&](?:ac=(?:videolist|detail))?.*[?&]ids=[\w-]+", re.IGNORECASE)
_HTML_DETAIL_RE = re.compile(r"/index\.php/vod/detail/id/[\w-]+\.html", re.IGNORECASE)


class MaccmsAdapter(PlatformAdapter):
    """MacCMS 采集站详情 URL → 容器 MediaItem。"""

    name = "maccms"
    platform = Platform.MACMS
    display_name = "影视资源 (MacCMS)"
    url_patterns = [_JSON_DETAIL_RE, _HTML_DETAIL_RE]
    priority = 0

    async def parse(self, url: str) -> Optional[MediaItem]:
        """详情 URL → 容器。失败返回 None（不抛，让链路优雅降级）。"""
        vod_id = self._resolve_vod_id(url)
        if vod_id is None:
            return None
        try:
            movie = await fetch_detail(vod_id)
        except Exception as exc:  # noqa: BLE001 — 数据级失败按契约返 None
            logger.info("maccms 解析详情失败 %s: %s", url, exc)
            return None
        if movie is None or not movie.episodes:
            return None
        return build_vod_container(movie)

    def _resolve_vod_id(self, url: str) -> Optional[str]:
        """从 URL 提取 ``vod:<源名>:<id>`` 形式的详情键。

        通过 detail cache 按 id / URL 归属反查源——搜索过的影片直接
        命中；没搜索过的 URL 无法确定源（MacCMS id 只在源内唯一），
        返回 None。
        """
        from ...maccms.sources import default_store

        raw_id = ""
        if "/api.php/provide/vod/" in url:
            import urllib.parse as up

            query = up.parse_qs(up.urlsplit(url).query)
            ids = query.get("ids") or []
            raw_id = ids[0].strip() if ids else ""
        else:
            m = re.search(r"/vod/detail/id/([\w-]+)\.html", url, re.IGNORECASE)
            raw_id = m.group(1) if m else ""
        if not raw_id:
            return None
        st = default_store()
        movie = st.find_detail_by_raw_id(raw_id)
        return movie.id if movie is not None else None

    def supported_media_types(self) -> list[str]:
        from ...core.models import MediaType

        return [MediaType.VIDEO.value, MediaType.COLLECTION.value]

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<MaccmsAdapter platform={self.platform.value}>"
