"""MacCMS 平台适配器 + 影视页 UI 冒烟测试。"""

from __future__ import annotations

import sys

import pytest

from doubi.maccms.catalog import normalize_vod
from doubi.maccms.sources import SourceStore

pytestmark = pytest.mark.gui


def _require_gui() -> None:
    try:
        import PySide6  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"PySide6 not installed: {exc}")


@pytest.fixture(scope="module")
def qapp():
    _require_gui()
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class TestMaccmsAdapter:
    def test_matches_only_maccms_detail_urls(self):
        from doubi.platforms.maccms import MaccmsAdapter

        ad = MaccmsAdapter()
        assert ad.match_url("https://x.com/api.php/provide/vod/?ac=videolist&ids=42")
        assert ad.match_url("https://x.com/index.php/vod/detail/id/42.html")
        assert not ad.match_url("https://www.bilibili.com/video/BV1xx")
        assert not ad.match_url("https://v.douyin.com/abc")
        assert not ad.match_url("https://x.com/api.php/provide/vod/?ac=videolist&wd=test")

    def test_registered_in_registry(self):
        from doubi.core.models import Platform
        from doubi.core.registry import PlatformRegistry

        ad = PlatformRegistry.get(Platform.MACMS)
        assert ad.name == "maccms"

    @pytest.mark.asyncio
    async def test_parse_returns_container(self, monkeypatch, tmp_path):
        from doubi.maccms.sources import MaccmsSource, source_id

        store = SourceStore(tmp_path / "s.json")
        src = MaccmsSource(id=source_id("https://reg-host.example/vod/"),
                           url="https://reg-host.example/api.php/provide/vod/",
                           name="注册源")
        store.upsert(src)
        monkeypatch.setattr("doubi.maccms.sources.default_store", lambda: store)

        async def fake_fetch_detail(vod_id):
            return normalize_vod({
                "vod_id": 3, "vod_name": "注册片",
                "vod_play_url": "1$https://r.com/1.m3u8",
            }, "注册源")

        monkeypatch.setattr("doubi.platforms.maccms.adapter.fetch_detail", fake_fetch_detail)
        from doubi.platforms.maccms import MaccmsAdapter

        ad = MaccmsAdapter()
        url = "https://reg-host.example/index.php/vod/detail/id/3.html"
        # 无缓存时 URL 无法映射回 vod 键 → None（优雅降级）
        assert await ad.parse(url) is None
        # 缓存命中后（模拟搜索过）可解析出容器
        cached = normalize_vod({"vod_id": 3, "vod_name": "注册片"}, "注册源")
        cached.source_id = src.id
        store.cache_detail(cached)
        item = await ad.parse(url)
        assert item is not None
        assert len(item.children) == 1

    @pytest.mark.asyncio
    async def test_parse_failure_returns_none(self, monkeypatch, tmp_path):
        from doubi.maccms.sources import MaccmsSource, source_id

        store = SourceStore(tmp_path / "s.json")
        src = MaccmsSource(id=source_id("https://reg2-host.example/vod/"),
                           url="https://reg2-host.example/api.php/provide/vod/",
                           name="注册源2")
        store.upsert(src)
        monkeypatch.setattr("doubi.maccms.sources.default_store", lambda: store)

        async def boom(vod_id):
            raise ValueError("内容详情为空")

        monkeypatch.setattr("doubi.platforms.maccms.adapter.fetch_detail", boom)
        cached = normalize_vod({"vod_id": 4, "vod_name": "空片"}, "注册源2")
        cached.source_id = src.id
        store.cache_detail(cached)

        from doubi.platforms.maccms import MaccmsAdapter

        ad = MaccmsAdapter()
        url = "https://reg2-host.example/index.php/vod/detail/id/4.html"
        assert await ad.parse(url) is None


# ---------------------------------------------------------------------------
# 影视页（offscreen 冒烟）
# ---------------------------------------------------------------------------


@pytest.fixture()
def media_page(qapp):
    pytest.importorskip("PySide6")
    from doubi.ui.pages.media import build_media_widgets

    cls, _ = build_media_widgets()
    page = cls()
    yield page
    page.deleteLater()


def test_media_page_builds(media_page):
    assert media_page.objectName() == "mediaPage"
    assert media_page.table.columnCount() == 5


def test_media_page_hot_card_hides_when_disabled(media_page, monkeypatch):
    from doubi.core.config import AppConfig

    cfg = AppConfig()
    cfg.maccms_douban_enabled = False
    media_page.refresh_config(cfg)
    media_page._refresh_hot_visibility()
    assert media_page._hot_card.isVisibleTo(media_page) is False


def test_media_page_populate_hot(media_page, qtbot=None):
    subjects = [
        {"id": f"douban:u{i}", "title": f"片{i}", "poster": "",
         "douban_url": "", "rating": "8.0", "source": "豆瓣发现"}
        for i in range(4)
    ]
    media_page._populate_hot(subjects)
    assert media_page._hot_grid.count() == 4


def test_media_page_hot_page_rotation(media_page):
    """换一批 / 切分类的翻页游标语义。"""
    assert media_page._hot_page == 0
    media_page._on_hot_next_page()
    media_page._on_hot_next_page()
    assert media_page._hot_page == 2
    # 切分类 / 标签归零
    media_page._on_kind_changed("movie")
    assert media_page._hot_page == 0
    media_page._on_hot_next_page()
    media_page._on_tag_changed(0)
    assert media_page._hot_page == 0


def test_media_page_refresh_config_rearms_hot(media_page, monkeypatch):
    """豆瓣热门从关到开：重置懒加载游标，下次显示重新拉取。"""
    from doubi.core.config import AppConfig

    media_page._hot_loaded = True
    cfg_off = AppConfig()
    cfg_off.maccms_douban_enabled = False
    media_page.refresh_config(cfg_off)
    cfg_on = AppConfig()
    cfg_on.maccms_douban_enabled = True
    media_page.refresh_config(cfg_on)
    assert media_page._hot_loaded is False


def test_media_page_requires_keyword(media_page):
    # 空关键词直接提示，不进入 loading
    media_page._on_search()
    assert media_page._stack.currentWidget() is media_page._empty_state


def test_media_page_populate_table(media_page):
    movie = normalize_vod({"vod_id": 1, "vod_name": "表格片",
                           "vod_score": "7.7", "vod_year": "2024",
                           "vod_remarks": "HD"}, "测试源")
    media_page._results = [movie]
    media_page._populate_table()
    assert media_page.table.rowCount() == 1
    assert media_page.table.item(0, 0).text() == "表格片"
