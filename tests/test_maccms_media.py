"""doubi.maccms.media 测试 — MediaItem 桥接与分享页解析挂钩。"""

from __future__ import annotations

import pytest

from doubi.maccms.catalog import normalize_vod
from doubi.maccms.media import (
    build_episode_item,
    build_vod_container,
    ensure_resolvable,
)


@pytest.fixture()
def movie():
    return normalize_vod({
        "vod_id": 7, "vod_name": "测试剧", "vod_score": "8.0",
        "vod_pic": "https://p.com/7.jpg",
        "vod_play_url": (
            "第1集$https://a.com/1.m3u8#第2集$https://a.com/2.m3u8"
            "$$$第1集$https://b.com/1.mp4"
        ),
    }, "测试源")


class TestBuildItems:
    def test_episode_flags_hls_and_direct(self, movie):
        ep0 = movie.episodes[0]
        item = build_episode_item(movie, ep0, 1)
        assert item.platform.value == "maccms"
        assert item.extra["is_hls"] is True
        assert item.extra["is_direct_video"] is False
        assert item.source_url == "https://a.com/1.m3u8"
        ep2 = movie.episodes[2]
        item2 = build_episode_item(movie, ep2, 3)
        assert item2.extra["is_hls"] is False
        assert item2.extra["is_direct_video"] is True

    def test_episode_naming_is_filename_safe(self, movie):
        movie.title = "剧名/第<一>季:集*"
        item = build_episode_item(movie, movie.episodes[0], 1)
        assert not any(c in item.title for c in '<>/:*?"\\|')
        assert item.title.endswith("第01集")

    def test_container_has_children(self, movie):
        container = build_vod_container(movie)
        assert len(container.children) == 3
        assert all(c.extra.get("maccms") for c in container.children)
        assert container.extra["episode_count"] == 3

    def test_container_needs_expansion(self, movie):
        # pipeline 对容器的硬约束：容器必须先展开，children 逐集下载
        assert build_vod_container(movie).needs_expansion()


@pytest.mark.asyncio
async def test_ensure_resolvable_rewrites_share_page(monkeypatch, movie):
    share_ep = normalize_vod({
        "vod_id": 7, "vod_name": "分享页剧",
        "vod_play_url": "第1集$https://share.example/s/abc",
    }, "测试源")
    item = build_episode_item(share_ep, share_ep.episodes[0], 1)

    async def fake_resolve(url, **kw):
        return {"url": "https://cdn.example/v/1/index.m3u8", "resolved": True}

    monkeypatch.setattr("doubi.maccms.media.resolve_media_url", fake_resolve)
    out = await ensure_resolvable(item)
    assert out.source_url == "https://cdn.example/v/1/index.m3u8"
    assert out.extra["is_hls"] is True
    assert out.extra["resolved_from"] == "https://share.example/s/abc"


@pytest.mark.asyncio
async def test_ensure_resolvable_passthrough_for_direct(movie):
    item = build_episode_item(movie, movie.episodes[0], 1)
    out = await ensure_resolvable(item)  # m3u8 直链不应触发任何解析
    assert out.source_url == "https://a.com/1.m3u8"


@pytest.mark.asyncio
async def test_ensure_resolvable_failure_keeps_original(monkeypatch):
    share_ep = normalize_vod({
        "vod_id": 8, "vod_name": "解析失败剧",
        "vod_play_url": "第1集$https://share.example/s/dead",
    }, "测试源")
    item = build_episode_item(share_ep, share_ep.episodes[0], 1)

    async def fail_resolve(url, **kw):
        return {"url": url, "resolved": False}

    monkeypatch.setattr("doubi.maccms.media.resolve_media_url", fail_resolve)
    out = await ensure_resolvable(item)
    assert out.source_url == "https://share.example/s/dead"
    assert "resolved_from" not in out.extra
