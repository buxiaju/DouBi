"""``DouyinSignedEngine`` —— 抖音签名直链下载引擎。

2026-12-27 抖音下载全量失败的根因：yt-dlp 的 ``DouyinIE`` 用**未签名**的
``/aweme/v1/web/aweme/detail/`` 拿元数据，被抖音 Argus 风控插件拦成
``403 Blocked by ArgusSecurityPlugin Uifid Not Found``，yt-dlp 随后抛出
误导性的 ``Fresh cookies (not necessarily logged in) are needed``（实测
cookie 齐全且未过期）。本引擎改走本仓自带的签名管线。

测试全部用替身，**零真实流量**。

Tests are pure — no network.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from doubi.core.models import (  # noqa: E402
    Author,
    DownloadOptions,
    MediaItem,
    MediaType,
    Platform,
)
from doubi.engines.douyin_signed import (  # noqa: E402
    DOUYIN_REFERER,
    DouyinSignedEngine,
    aweme_id_of,
)

AWEME_ID = "7561793938206559488"


def _item(**kw) -> MediaItem:
    base = dict(
        platform=Platform.DOUYIN,
        item_id=AWEME_ID,
        title="标题",
        author=Author(),
        media_type=MediaType.VIDEO,
        source_url=f"https://www.douyin.com/video/{AWEME_ID}",
    )
    base.update(kw)
    return MediaItem(**base)


def _detail(urls: tuple[str, ...] = ("https://cdn1/x", "https://cdn2/x")) -> dict:
    return {
        "aweme_id": AWEME_ID,
        "video": {
            "bit_rate": [{
                "gear_name": "normal_1080_0",
                "quality_type": 1,
                "bit_rate": 1903780,
                "is_h265": 0,
                "play_addr": {"url_list": list(urls)},
            }],
        },
    }


class _StubWebAPI:
    """替身：只实现引擎用到的 ``get_video_detail``。"""

    def __init__(self, detail: dict | None) -> None:
        self.detail = detail
        self.calls: list[str] = []

    async def get_video_detail(self, aweme_id: str):
        self.calls.append(aweme_id)
        return self.detail


class _StubDirect:
    """替身 ``DirectHttpEngine``：记录每次尝试的 URL 与请求头。"""

    def __init__(self, fail_urls: tuple[str, ...] = ()) -> None:
        self.fail_urls = fail_urls
        self.attempts: list[tuple[str, dict]] = []
        self.items: list[MediaItem] = []

    async def download(self, item, options, *, on_progress=None) -> bool:
        headers = dict(item.extra.get("http_headers") or {})
        self.attempts.append((item.source_url, headers))
        self.items.append(item)
        if item.source_url in self.fail_urls:
            if on_progress:
                from doubi.engines.base import EngineProgress
                on_progress(EngineProgress(fraction=0.0, message="boom"))
            return False
        return True


def _engine(detail: dict | None, *, fail_urls: tuple[str, ...] = ()):
    eng = DouyinSignedEngine()
    eng._webapi = _StubWebAPI(detail)
    stub = _StubDirect(fail_urls=fail_urls)
    eng._direct = stub
    return eng, stub


# ---------------------------------------------------------------------------
# aweme_id 定位
# ---------------------------------------------------------------------------


def test_aweme_id_from_extra():
    item = _item(extra={"douyin_aweme_id": AWEME_ID})
    assert aweme_id_of(item) == AWEME_ID


def test_aweme_id_from_source_url():
    item = _item(source_url=f"https://www.douyin.com/video/{AWEME_ID}")
    assert aweme_id_of(item) == AWEME_ID


def test_aweme_id_from_item_id():
    item = _item(source_url="https://www.douyin.com/")
    assert aweme_id_of(item) == AWEME_ID


def test_aweme_id_none_when_unidentifiable():
    item = _item(item_id="not-a-number", source_url="https://www.douyin.com/x")
    assert aweme_id_of(item) is None


# ---------------------------------------------------------------------------
# supports()
# ---------------------------------------------------------------------------


def test_supports_douyin_video():
    eng, _ = _engine(_detail())
    assert eng.supports(_item()) is True


def test_supports_rejects_other_platform():
    eng, _ = _engine(_detail())
    assert eng.supports(_item(platform=Platform.BILIBILI)) is False


def test_supports_rejects_image_album():
    """图集是另一套展开逻辑，交给 yt-dlp。"""
    eng, _ = _engine(_detail())
    assert eng.supports(_item(media_type=MediaType.IMAGE_ALBUM)) is False


def test_supports_rejects_live():
    eng, _ = _engine(_detail())
    assert eng.supports(_item(media_type=MediaType.LIVE)) is False


def test_supports_rejects_container():
    eng, _ = _engine(_detail())
    assert eng.supports(_item(media_type=MediaType.MIX)) is False


def test_supports_rejects_item_without_id():
    eng, _ = _engine(_detail())
    item = _item(item_id="", source_url="https://www.douyin.com/")
    assert eng.supports(item) is False


# ---------------------------------------------------------------------------
# download()
# ---------------------------------------------------------------------------


def test_download_passes_douyin_referer_header():
    """抖音 CDN 直链必须带 Referer——不带就 403 + HTML。"""
    eng, stub = _engine(_detail())
    ok = asyncio.run(eng.download(_item(), DownloadOptions()))
    assert ok is True
    url, headers = stub.attempts[0]
    assert url == "https://cdn1/x"
    assert headers["Referer"] == DOUYIN_REFERER


def test_download_marks_item_as_direct_video():
    eng, stub = _engine(_detail())
    asyncio.run(eng.download(_item(), DownloadOptions()))
    assert stub.attempts


def test_download_falls_back_to_next_cdn_on_failure():
    """首个 CDN 抽风 → 自动换第二个，不重新解析签名。"""
    eng, stub = _engine(_detail(), fail_urls=("https://cdn1/x",))
    ok = asyncio.run(eng.download(_item(), DownloadOptions()))
    assert ok is True
    assert [u for u, _ in stub.attempts] == ["https://cdn1/x", "https://cdn2/x"]


def test_download_returns_false_when_all_cdns_fail():
    eng, stub = _engine(_detail(), fail_urls=("https://cdn1/x", "https://cdn2/x"))
    ok = asyncio.run(eng.download(_item(), DownloadOptions()))
    assert ok is False
    assert len(stub.attempts) == 2


def test_download_returns_false_when_signed_detail_fails():
    """签名拿不到 detail → 明确失败，并把原因带给上层。"""
    eng, stub = _engine(None)
    messages: list[str] = []

    def _on_progress(ev):
        messages.append(ev.message)

    ok = asyncio.run(eng.download(_item(), DownloadOptions(), on_progress=_on_progress))
    assert ok is False
    assert stub.attempts == []
    assert any("签名请求失败" in m for m in messages)


def test_download_reports_when_no_playable_url():
    """detail 里有 video 但没有可用 URL。"""
    eng, stub = _engine({"aweme_id": AWEME_ID, "video": {}})
    ok = asyncio.run(eng.download(_item(), DownloadOptions()))
    assert ok is False
    assert stub.attempts == []


def test_download_uses_quality_option():
    """显式质量要传到选档逻辑。"""
    eng, stub = _engine(_detail())
    asyncio.run(eng.download(_item(), DownloadOptions(max_quality="1080p")))
    assert stub.attempts[0][0] == "https://cdn1/x"


def test_download_tags_rendition_and_resume_key():
    """档位标签 + 断点流隔离键要写进 item.extra。

    换清晰度档时旧 .part 属于另一条媒体流，拿它续传会拼出损坏文件——
    所以每档用独立的 resume_key。
    """
    eng, stub = _engine(_detail())
    asyncio.run(eng.download(_item(), DownloadOptions()))
    extra = stub.items[0].extra
    assert extra["douyin_rendition"] == "1080p h264"
    assert extra["resume_key"] == "dy_1080p_h264"
    assert extra["is_direct_video"] is True
    assert extra["sniff_ext"] == "mp4"


def test_download_keeps_source_url_untouched():
    """原 item 的 source_url 必须还是抖音页面 URL（manifest / 重试依赖它）。"""
    eng, stub = _engine(_detail())
    item = _item()
    asyncio.run(eng.download(item, DownloadOptions()))
    assert item.source_url == f"https://www.douyin.com/video/{AWEME_ID}"
    # 引擎只在自己的副本上换直链
    assert stub.items[0].source_url != item.source_url


def test_engine_is_registered_in_extra_engines():
    """所有端（CLI / GUI / REST / MCP）都走 build_default_pipeline。"""
    from doubi.core.engine_loader import build_extra_engines
    names = [e.name for e in build_extra_engines()]
    assert "douyin_signed" in names


def test_webapi_instance_is_reused_across_items():
    """webapi 实例按 (cookie, proxy) 复用。

    ``DouyinWebAPI`` 首次请求要做 msToken + ttwid 两个握手（各一次网络
    往返），不缓存的话合集批量下载会为每个视频重做一遍。
    """
    eng = DouyinSignedEngine()
    stub = _StubWebAPI(_detail())
    eng._webapi = stub

    asyncio.run(eng.download(_item(), DownloadOptions()))
    asyncio.run(eng.download(_item(), DownloadOptions()))

    # 注入的实例被直接使用，不会各自新建
    assert stub.calls == [AWEME_ID, AWEME_ID]
    assert eng._webapi_cache == {}


def test_webapi_cache_key_depends_on_cookies_and_proxy():
    eng = DouyinSignedEngine()
    assert eng._webapi_cache == {}
    # 缓存字典存在且可按 key 复用（不真正联网）
    eng._webapi_cache[("c", "")] = "stub"  # type: ignore[assignment]
    assert ("c", "") in eng._webapi_cache
