"""抖音清晰度分档与 CDN 直链选择（``doubi.platforms.douyin.playurl``）。

背景：2026-12-27 抖音下载全量失败的根因是 yt-dlp 的 ``DouyinIE`` 用
**未签名**请求拿元数据，被抖音 Argus 风控插件拦成
``403 Blocked by ArgusSecurityPlugin Uifid Not Found``，yt-dlp 误报成
``Fresh cookies (not necessarily logged in) are needed``。本仓改走自带的
签名管线后，需要自己从 aweme detail 里挑清晰度档位——本模块就是那部分。

**测试数据全部来自实测**（ffprobe 量过真实分辨率，见 playurl 模块
docstring 的档位表），所以这里的期望值是**钉死的向量**——抖音改了
gear_name 语义或档位命名，测试就会红，这正是我们要的。

Tests are pure — no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from doubi.platforms.douyin.playurl import (  # noqa: E402
    extract_renditions,
    parse_quality_token,
    rendition_urls,
    select_renditions,
)


def _br(gear: str, *, quality_type: int = 1, bitrate: int = 1903780,
        is_h265: int = 0, hosts: tuple[str, ...] = ("a", "b")) -> dict:
    """构造一条 ``video.bit_rate[]`` 条目。"""
    return {
        "gear_name": gear,
        "quality_type": quality_type,
        "bit_rate": bitrate,
        "is_h265": is_h265,
        "play_addr": {
            "url_list": [
                f"https://{h}.douyinvod.com/x/{gear}?a=6383" for h in hosts
            ],
        },
    }


def _detail(*bit_rates: dict, play: bool = True, download: bool = True) -> dict:
    video: dict = {}
    if bit_rates:
        video["bit_rate"] = list(bit_rates)
    if play:
        video["play_addr"] = {"url_list": ["https://p.douyinvod.com/play?x=1"]}
    if download:
        video["download_addr"] = {"url_list": ["https://d.douyinvod.com/dl/main.mp4"]}
    return {"aweme_id": "7561793938206559488", "video": video}


# ---------------------------------------------------------------------------
# gear_name → 档位解析（实测映射）
# ---------------------------------------------------------------------------


def test_gear_normal_1080_maps_to_1080p_h264():
    rends = extract_renditions(_detail(_br("normal_1080_0")))
    top = rends[0]
    assert top.resolution == 1080
    assert top.codec == "h264"
    assert top.family == "normal"
    assert top.label == "1080p h264"


def test_gear_4_is_4k_not_four_pixels():
    """``adapt_lowest_4_1`` 里的 "4" 是 4K（实测 3840x2160）。"""
    rends = extract_renditions(_detail(_br("adapt_lowest_4_1", is_h265=1)))
    top = rends[0]
    assert top.resolution == 2160
    assert top.codec == "hevc"
    assert top.family == "adapt_lowest"


def test_gear_540_tier_keeps_douyin_label():
    """``540`` 档实测高度 576，但对外标 540——沿用抖音的标法。"""
    rends = extract_renditions(_detail(_br("low_540_0", quality_type=292)))
    assert rends[0].resolution == 540
    assert rends[0].family == "low"


def test_gear_1440_maps_to_1440p():
    rends = extract_renditions(_detail(_br("adapt_lowest_1440_1", is_h265=1)))
    assert rends[0].resolution == 1440


def test_codec_falls_back_to_gear_suffix_without_is_h265():
    """没有 ``is_h265`` 标志时按末尾变体位判（_1 = hevc / _0 = h264）。"""
    entry = _br("normal_720_1")
    entry.pop("is_h265")
    rends = extract_renditions(_detail(entry))
    assert rends[0].codec == "hevc"


def test_unknown_gear_is_skipped_not_crashed():
    rends = extract_renditions(_detail(_br("mystery_tier_0")))
    # 未知的 gear 不进档位表，但 play_addr / download_addr 兜底还在
    assert all(r.gear in ("play_addr", "download_addr") for r in rends)


# ---------------------------------------------------------------------------
# 同档位合并（抖音对不同 CDN host 会把同一阶梯重复给一遍）
# ---------------------------------------------------------------------------


def test_same_gear_across_cdn_hosts_is_merged():
    a = _br("normal_1080_0", hosts=("h1",))
    b = _br("normal_1080_0", hosts=("h2",))
    rends = extract_renditions(_detail(a, b))
    video_rends = [r for r in rends if r.gear == "normal_1080_0"]
    assert len(video_rends) == 1
    assert len(video_rends[0].urls) == 2


def test_merged_rendition_keeps_highest_bitrate():
    a = _br("normal_1080_0", bitrate=100)
    b = _br("normal_1080_0", bitrate=900)
    rends = extract_renditions(_detail(a, b))
    assert rends[0].bitrate == 900


def test_distinct_gears_stay_separate():
    rends = extract_renditions(_detail(
        _br("normal_1080_0"),
        _br("normal_720_0", quality_type=10),
    ))
    videos = [r for r in rends if r.resolution > 0]
    assert {r.resolution for r in videos} == {1080, 720}


# ---------------------------------------------------------------------------
# 选档：best / 显式尺寸
# ---------------------------------------------------------------------------


def test_best_picks_standard_1080p_h264():
    """``best`` 落在标准 progressive 档的最高分辨率 = normal_1080_0。

    与旧 yt-dlp 路径实测交付的 ``play_addr``（同为 1920x1080 h264）一致，
    所以这个默认不引入行为突变。
    """
    detail = _detail(
        _br("normal_1080_0"),
        _br("normal_720_0", quality_type=10, bitrate=1687097),
        _br("adapt_lowest_4_1", quality_type=72, bitrate=2077426, is_h265=1),
        _br("adapt_lowest_1440_1", quality_type=7, bitrate=1288880, is_h265=1),
    )
    top = select_renditions(detail, "best")[0]
    assert (top.resolution, top.codec, top.family) == (1080, "h264", "normal")


def test_best_falls_back_to_abr_family_when_no_standard_rendition():
    detail = _detail(
        _br("adapt_lowest_4_1", quality_type=72, bitrate=2077426, is_h265=1),
    )
    top = select_renditions(detail, "best")[0]
    assert top.resolution == 2160


def test_explicit_1080p_prefers_standard_over_abr_same_height():
    detail = _detail(
        _br("normal_1080_0"),
        _br("adapt_lowest_1080_1", quality_type=2, bitrate=779577, is_h265=1),
    )
    top = select_renditions(detail, "1080p")[0]
    assert (top.resolution, top.codec, top.family) == (1080, "h264", "normal")


def test_explicit_4k_selects_the_4k_abr_rendition():
    detail = _detail(
        _br("normal_1080_0"),
        _br("adapt_lowest_4_1", quality_type=72, bitrate=2077426, is_h265=1),
    )
    top = select_renditions(detail, "4k")[0]
    assert top.resolution == 2160


def test_explicit_720p_excludes_higher_tiers():
    detail = _detail(
        _br("normal_1080_0"),
        _br("normal_720_0", quality_type=10, bitrate=1687097),
        _br("low_540_0", quality_type=292, bitrate=1196481),
    )
    top = select_renditions(detail, "720p")[0]
    assert top.resolution == 720
    assert [r.resolution for r in select_renditions(detail, "720p")] == [720, 540, 0, 0]


def test_best_does_not_upgrade_to_4k_on_failure():
    detail = _detail(_br("normal_1080_0"), _br("adapt_lowest_4_1"), _br("low_720_0"))
    assert [r.resolution for r in select_renditions(detail)] == [1080, 720, 0, 0]


def test_higher_bitrate_urls_first_and_no_repeated_attempts():
    low = _br("normal_720_0", bitrate=100, hosts=("a", "a"))
    high = _br("normal_720_0", bitrate=900, hosts=("b", "b"))
    detail = _detail(low, high, download=False)
    detail["video"]["play_addr"] = low["play_addr"]
    for entries in ([low, high], [high, low]):
        detail["video"]["bit_rate"] = entries
        attempts = [url for r in select_renditions(detail) for url in r.urls]
        assert attempts == [high["play_addr"]["url_list"][0], low["play_addr"]["url_list"][0]]


def test_invalid_ladder_keeps_default_addresses():
    detail = _detail()
    detail["video"]["bit_rate"] = 123
    assert [r.gear for r in select_renditions(detail)] == ["play_addr", "download_addr"]


def test_explicit_quality_below_every_rendition_uses_lowest_available():
    detail = _detail(
        _br("normal_1080_0"),
        _br("adapt_lowest_4_1", quality_type=72, bitrate=2077426, is_h265=1),
    )
    top = select_renditions(detail, "360p")[0]
    # 没有 <= 360 的档 → 退回最低可用档（1080，而不是 4K）
    assert top.resolution == 1080


def test_select_returns_same_height_renditions_first():
    """同高度的不同编码要排在最前面，作为同档位的降级备选。"""
    detail = _detail(
        _br("normal_1080_0"),
        _br("adapt_lowest_1080_1", quality_type=2, bitrate=779577, is_h265=1),
        _br("normal_720_0", quality_type=10, bitrate=1687097),
    )
    rends = select_renditions(detail, "best")
    assert [r.resolution for r in rends[:2]] == [1080, 1080]
    assert rends[0].codec == "h264"


def test_select_on_empty_detail_returns_empty():
    assert select_renditions({}, "best") == []
    assert select_renditions({"video": {}}, "best") == []


# ---------------------------------------------------------------------------
# URL 摊平
# ---------------------------------------------------------------------------


def test_rendition_urls_flattens_without_duplicates():
    detail = _detail(
        _br("normal_1080_0", hosts=("h1", "h2")),
        _br("normal_720_0", quality_type=10, hosts=("h3",)),
    )
    urls = rendition_urls(select_renditions(detail, "best"))
    assert len(urls) == len(set(urls))
    # 首选档位的 URL 在最前
    assert "normal_1080_0" in urls[0]


def test_rendition_urls_includes_fallback_addresses():
    """play_addr / download_addr 是最后兜底，必须在候选序列里。"""
    detail = _detail(_br("normal_1080_0"))
    urls = rendition_urls(select_renditions(detail, "best"))
    assert any("play?x=1" in u for u in urls)
    assert any("dl/main.mp4" in u for u in urls)


# ---------------------------------------------------------------------------
# 质量名解析
# ---------------------------------------------------------------------------


def test_parse_quality_token_known_values():
    assert parse_quality_token("1080p") == 1080
    assert parse_quality_token("720p") == 720
    assert parse_quality_token("4k") == 2160
    assert parse_quality_token("2160p") == 2160
    assert parse_quality_token("1080") == 1080


def test_parse_quality_token_non_sizes():
    assert parse_quality_token("best") is None
    assert parse_quality_token("") is None
    assert parse_quality_token("garbage") is None
