"""抖音可播放直链解析：签名 aweme detail → CDN 直链 + 清晰度分档。

为什么需要这个模块（2026-12-27 实测根因）
----------------------------------------

yt-dlp 的 ``DouyinIE`` 用**未签名**的
``/aweme/v1/web/aweme/detail/?aweme_id=...`` 请求拿元数据。抖音的 Argus
风控插件对这种裸请求直接回::

    HTTP 403  Blocked by ArgusSecurityPlugin Uifid Not Found

yt-dlp 拿到空 body 后抛::

    ERROR: [Douyin] <id>: Fresh cookies (not necessarily logged in) are needed

这条报错**极具误导性**——cookie 是好的（本仓 cookie 里 ``s_v_web_id`` /
``ttwid`` / ``sessionid`` 齐全且未过期），坏的是「请求没带 ``uifid``
+ 签名」。实测两道门是**串行**的：

| 请求形态 | 抖音返回 |
| --- | --- |
| 裸请求（= yt-dlp 的行为） | 403 ``Uifid Not Found`` |
| + ``uifid`` query | 403 ``Signature Not Found`` |
| + ``uifid`` + ``a_bogus`` + ``x-secsdk-web-signature``（本仓 webapi） | 200 正常 aweme_detail |

补 ``msToken`` cookie 对这两道门**无效**（实测加与不加都是同一道门）。

结论：抖音下载**不能**再依赖 yt-dlp 的 ``DouyinIE``，必须走本仓自带的
签名管线（:mod:`doubi.platforms.douyin.webapi`）。本模块负责把签名拿到
的 aweme detail 里的 CDN 直链挑出来。

CDN 直链的两个实测要点
----------------------

1. **必须带 ``Referer: https://www.douyin.com/``**：不带时 CDN 回
   ``403`` + 350 字节的 ``<!DOCTYPE html>``；带上才给 ``206 video/mp4``。
   （``download_addr`` 例外，不带也能下——但带上也无害。）
2. URL 路径**没有扩展名**（``.../o8B4EgRRM8GTcCidAQ8IAfDF7X8ePRBBeKs7lQ``），
   文件类型只能靠响应头 ``Content-Type`` 判定。

清晰度档位
----------

``video.bit_rate`` 是抖音给的**清晰度阶梯**，每档带 3 个 CDN 镜像 URL。
本模块用 ``gear_name`` 解析档位，映射表**逐条实测**（ffprobe 量真实分辨率）：

===========================  ==========  ======  ==========
``gear_name``               实测分辨率    编码     码率 (bps)
===========================  ==========  ======  ==========
``normal_1080_0``           1920x1080    h264    1903780
``normal_720_0``            1280x720     h264    1687097
``low_720_0``               1280x720     h264    1323498
``low_540_0``               1024x576     h264    1196481
``adapt_low_540_0``         1024x576     h264    815747
``adapt_lowest_4_1``        3840x2160    hevc    2077426
``adapt_lowest_1440_1``     2560x1440    hevc    1288880
``adapt_lowest_1080_1``     1920x1080    hevc    779577
``adapt_lowest_720_1``      1280x720     hevc    581025
``adapt_540_1``             1024x576     hevc    528980
===========================  ==========  ======  ==========

两点容易踩的坑：

* ``adapt_lowest_4_1`` 里的 ``"4"`` 是 **4K**（实测 3840x2160），不是 4 像素；
  ``normal_1080_0`` 里的 ``"1080"`` 是**高度**。
* ``adapt_*`` / ``adapt_lowest_*`` 是 **ABR 自适应阶梯**条目（低码率、画质
  反而不如标准档）。``normal_*`` / ``low_*`` 才是标准 progressive 档。

所以排序把「档族」放在分辨率**之前**（见 :data:`_FAMILY_RANK`），
``best`` 默认落在 ``normal_1080_0`` = 1920x1080 h264 —— 与旧 yt-dlp 路径
实测交付的 ``play_addr``（同为 1920x1080 h264）**完全一致**，不引入
行为突变；4K 这类高码率 ABR 档只在用户显式点名（如 ``max_quality=4k``）时才会被选中。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger("doubi.platforms.douyin.playurl")


# ---------------------------------------------------------------------------
# 档位映射（实测值，见模块 docstring）
# ---------------------------------------------------------------------------

#: ``gear_name`` 里的清晰度 token → 档位高度。
#:
#: ``"4"`` 是抖音对 4K 的写法（实测 ``adapt_lowest_4_1`` = 3840x2160）；
#: ``"540"`` 档实测高度是 576，但抖音对外就标 540，沿用它的标法。
_GEAR_RESOLUTION: dict[str, int] = {
    "4": 2160,
    "1440": 1440,
    "1080": 1080,
    "720": 720,
    "540": 540,
}

#: 档族排序权重——**越小越优先**。
#:
#: ``normal`` / ``low`` 是标准 progressive 档（画质正、兼容好）；
#: ``adapt*`` 是 ABR 自适应阶梯条目（低码率、画质反而更差），排后面。
_FAMILY_RANK: dict[str, int] = {
    "normal": 0,
    "low": 1,
    "adapt_low": 2,
    "adapt": 3,
    "adapt_lowest": 4,
}

#: 编码排序权重——同分辨率下优先 h264（Windows 原生兼容面更广）。
_CODEC_RANK: dict[str, int] = {"h264": 0, "hevc": 1}

#: 用户可选质量名 → 档位高度。
_QUALITY_ALIASES: dict[str, int] = {
    "4k": 2160,
    "2160p": 2160,
    "2k": 1440,
    "1440p": 1440,
    "1080p": 1080,
    "fullhd": 1080,
    "fhd": 1080,
    "720p": 720,
    "hd": 720,
    "540p": 540,
    "480p": 480,
    "360p": 360,
}

_RES_RE = re.compile(r"^\d+$")


@dataclass(frozen=True)
class PlayRendition:
    """一个清晰度档位及其 CDN 镜像。

    ``urls`` 是**等价**的 CDN 镜像（抖音同一档位给 3 个 host），按顺序
    尝试即可——某个 host 抽风时换一个，不用重新解析签名。
    """

    resolution: int
    codec: str
    bitrate: int
    gear: str
    family: str
    urls: tuple[str, ...] = field(default_factory=tuple)

    @property
    def label(self) -> str:
        """人类可读标签，例如 ``"1080p h264"``。"""
        return f"{self.resolution}p {self.codec}"

    @property
    def family_rank(self) -> int:
        return _FAMILY_RANK.get(self.family, 9)

    @property
    def codec_rank(self) -> int:
        return _CODEC_RANK.get(self.codec, 9)

    @property
    def sort_key(self) -> tuple[int, int, int, int]:
        """档位排序键：分辨率降序 → 档族升序 → 编码升序 → 码率降序。"""
        return (-self.resolution, self.family_rank, self.codec_rank, -self.bitrate)


def _url_list(container: Any) -> list[str]:
    """从 ``{"url_list": [...]}`` 形状里取出 URL 列表。"""
    if not isinstance(container, dict):
        return []
    urls = container.get("url_list")
    if not isinstance(urls, list):
        return []
    return [str(u) for u in urls if u]


def _resolution_from_gear(gear: str) -> Optional[int]:
    """从 ``gear_name`` 解析档位高度。

    ``gear_name`` 形状是 ``{family}_{resolution}_{codec_variant}``，但
    ``adapt_lowest`` 这类多词族名会把 token 撑长——所以不按位置切，
    而是**在所有 token 里找唯一落在清晰度表里的那个**。
    """
    for token in gear.split("_"):
        if token in _GEAR_RESOLUTION:
            return _GEAR_RESOLUTION[token]
    return None


def _family_from_gear(gear: str, resolution: Optional[int]) -> str:
    """从 ``gear_name`` 解析档族（去掉清晰度 token 与末尾编码变体）。"""
    tokens = gear.split("_")
    kept: list[str] = []
    for token in tokens:
        if token in _GEAR_RESOLUTION and resolution is not None:
            continue
        kept.append(token)
    # 末尾的编码变体（``0`` = h264 / ``1`` = hevc）不是档族的一部分
    if kept and kept[-1].isdigit() and len(kept[-1]) == 1:
        kept.pop()
    return "_".join(kept) or "other"


def _codec_of(entry: dict[str, Any], gear: str) -> str:
    """判断该档位是 h264 还是 hevc。

    优先用抖音给的 ``is_h265`` 标志；没有就退回 ``gear_name`` 末尾的
    变体位（``_0`` = h264 / ``_1`` = hevc）。
    """
    is_h265 = entry.get("is_h265")
    if isinstance(is_h265, bool):
        return "hevc" if is_h265 else "h264"
    if isinstance(is_h265, int):
        return "hevc" if is_h265 else "h264"
    tail = gear.rsplit("_", 1)[-1]
    if tail == "1":
        return "hevc"
    if tail == "0":
        return "h264"
    return "h264"


def extract_renditions(detail: dict[str, Any]) -> list[PlayRendition]:
    """从签名 aweme detail 提取全部可播放档位。

    数据来源与优先级：

    1. ``video.bit_rate[]`` —— 清晰度阶梯，主来源；
    2. ``video.play_addr`` —— 抖音的默认档（实测 1920x1080 h264），
       兜底用，清晰度未知故排最后；
    3. ``video.download_addr`` —— 最后兜底（实测 1280x720 h264，且
       不要求 Referer）。

    同 ``(resolution, codec)`` 的多个条目会**合并**（抖音对不同 CDN host
    会把同一档阶梯重复给一遍），URL 合并进 ``urls`` 列表。
    """
    video = detail.get("video") if isinstance(detail, dict) else None
    if not isinstance(video, dict):
        return []

    merged: dict[tuple[int, str, str], PlayRendition] = {}
    for entry in video.get("bit_rate") or []:
        if not isinstance(entry, dict):
            continue
        gear = str(entry.get("gear_name") or "")
        urls = _url_list(entry.get("play_addr"))
        if not gear or not urls:
            continue
        resolution = _resolution_from_gear(gear)
        if resolution is None:
            logger.debug("unknown gear_name %r; skipping", gear)
            continue
        codec = _codec_of(entry, gear)
        family = _family_from_gear(gear, resolution)
        try:
            bitrate = int(entry.get("bit_rate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        key = (resolution, codec, family)
        existing = merged.get(key)
        if existing is None:
            merged[key] = PlayRendition(
                resolution=resolution,
                codec=codec,
                bitrate=bitrate,
                gear=gear,
                family=family,
                urls=tuple(urls),
            )
            continue
        # 同一档位重复出现（不同 CDN host）——URL 合并，码率取高的
        extra = tuple(u for u in urls if u not in existing.urls)
        merged[key] = PlayRendition(
            resolution=existing.resolution,
            codec=existing.codec,
            bitrate=max(existing.bitrate, bitrate),
            gear=existing.gear,
            family=existing.family,
            urls=existing.urls + extra,
        )

    renditions = list(merged.values())

    # 兜底档：play_addr / download_addr（清晰度未知 → resolution=0，排序垫底）
    for container, gear in (
        (video.get("play_addr"), "play_addr"),
        (video.get("download_addr"), "download_addr"),
    ):
        urls = _url_list(container)
        if not urls:
            continue
        renditions.append(
            PlayRendition(
                resolution=0,
                codec="h264",
                bitrate=0,
                gear=gear,
                family=gear,
                urls=tuple(urls),
            )
        )
    return renditions


def parse_quality_token(token: str) -> Optional[int]:
    """把 ``max_quality`` 的用户可读值解析成档位高度。

    支持 ``"1080p"`` / ``"720p"`` / ``"4k"`` / ``"2160p"`` 等；
    ``"best"`` / ``"worst"`` 等非尺寸词返回 ``None``（由调用方走
    「最高质量」逻辑）。
    """
    q = (token or "").strip().lower()
    if not q or q in ("best", "worst", "highest", "lowest"):
        return None
    if q in _QUALITY_ALIASES:
        return _QUALITY_ALIASES[q]
    m = re.match(r"^(\d{3,4})p?$", q)
    if m:
        return int(m.group(1))
    return None


def select_renditions(
    detail: dict[str, Any],
    max_quality: str = "best",
) -> list[PlayRendition]:
    """按 ``max_quality`` 选出档位列表（首选在前，其余作降级备选）。

    选择规则
    --------

    * ``best``（默认）——只在**标准档族**（``normal`` / ``low``）里挑，
      取分辨率最高的一档；标准档族为空时才退回全部档位。
      实测落在 ``normal_1080_0`` = 1920x1080 h264，与旧 yt-dlp 路径交付的
      ``play_addr`` 完全一致。
    * 显式尺寸（``1080p`` / ``4k`` …）——跨全部档族取**不超过**目标高度
      的最高档；一档都没有就退回**最低**的可用档（更贴近「要小体积」的诉求）。

    返回值的第一项是首选档；紧随其后的是**同高度**的其它编码（换编码不
    换分辨率），再往后是其它高度——所以 CDN 镜像抽风时，引擎可以先在同一
    档位里换一个编码试，再降档。
    """
    renditions = extract_renditions(detail)
    if not renditions:
        return []

    target = parse_quality_token(max_quality)
    if target is None:
        standard = [r for r in renditions if r.family in ("normal", "low")]
        pool = standard or renditions
        chosen = sorted(pool, key=lambda r: r.sort_key)[0]
    else:
        eligible = [r for r in renditions if 0 < r.resolution <= target]
        if eligible:
            chosen = sorted(eligible, key=lambda r: r.sort_key)[0]
        else:
            positive = [r for r in renditions if r.resolution > 0]
            if positive:
                # 一档都不够低 → 退回**最低**的可用档
                lowest = min(r.resolution for r in positive)
                candidates = [r for r in positive if r.resolution == lowest]
                chosen = sorted(candidates, key=lambda r: r.sort_key)[0]
            else:
                chosen = sorted(renditions, key=lambda r: r.sort_key)[0]

    head_resolution = chosen.resolution
    head = sorted(
        (r for r in renditions if r.resolution == head_resolution),
        key=lambda r: r.sort_key,
    )
    rest = sorted(
        (r for r in renditions if r.resolution != head_resolution),
        key=lambda r: r.sort_key,
    )
    return head + rest


def rendition_urls(renditions: list[PlayRendition]) -> list[str]:
    """把档位列表摊平成**逐个尝试**的 URL 序列。

    首选档位的所有 CDN 镜像排前面，其余档位依次垫后——某个 host 403 /
    超时了就换下一个，不用重新解析签名。
    """
    urls: list[str] = []
    for rendition in renditions:
        for url in rendition.urls:
            if url not in urls:
                urls.append(url)
    return urls


__all__ = [
    "PlayRendition",
    "extract_renditions",
    "parse_quality_token",
    "rendition_urls",
    "select_renditions",
]
