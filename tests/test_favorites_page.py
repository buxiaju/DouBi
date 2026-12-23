"""Favorites page (M6.51 GUI 入口) — factory / 接线 / 行为三层测试.

与 ``tests/test_search_hot_pages.py`` 同模式：页面是 QWidget，需要事件
循环才能完整驱动，所以工厂级用例 pin 公共面（类名 / 常量 / i18n /
main_window 接线），行为级用例用 offscreen QApplication 直接实例化页面、
mock 掉数据源（``collect_favorites_async``），不发真实网络请求。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


pytestmark = pytest.mark.gui


def _require_gui() -> None:
    try:
        import PySide6  # noqa: F401
        import qfluentwidgets  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"GUI deps not installed: {exc}")


@pytest.fixture(scope="module")
def qapp():
    _require_gui()
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture()
def page(qapp, monkeypatch, tmp_path):
    """构造隔离配置下的 FavoritesPage（不发网络、不碰用户配置）。"""
    import doubi.core.config as config_mod

    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", cfg_path)

    from doubi.ui.pages.favorites import build_favorites_widgets

    cls, factory = build_favorites_widgets()
    assert factory is None
    return cls()


@pytest.fixture()
def logged_in_page(page, monkeypatch, tmp_path):
    """已登录态的 FavoritesPage（cookie 解析打桩，不碰真实 cookie 文件）。

    没有这层打桩，用例的结果就取决于**跑测试的机器上有没有登录态**
    ——本机有 cookie 时拉取会被放行，CI 上没有 cookie 时会撞上
    need_login 守卫提前 return，同样的断言两台机器结论相反。

    ``_run_async`` 也一并打桩成「只关协程、不执行」：任何意外走到
    派发路径的用例都**不会真的联网**。需要统计请求次数的用例自己
    覆盖成计数版本即可。
    """
    fake = tmp_path / "fake_cookies.txt"
    fake.write_text("x=1", encoding="utf-8")
    monkeypatch.setattr(
        page, "_resolve_douyin_cookies", lambda: fake,
    )
    monkeypatch.setattr(
        page, "_resolve_bilibili_cookies", lambda: str(fake),
    )
    monkeypatch.setattr(page, "_run_async", lambda coro: coro.close())
    return page


# ---------------------------------------------------------------------------
# 工厂 / 常量 / i18n（无 Qt 也有价值）
# ---------------------------------------------------------------------------


def test_factory_returns_widget_class():
    _require_gui()
    from doubi.ui.pages.favorites import build_favorites_widgets

    cls, factory = build_favorites_widgets()
    assert factory is None
    assert cls.__name__ == "FavoritesPage"
    assert hasattr(cls, "_build_ui") and callable(cls._build_ui)


def test_pages_module_exports_new_factory():
    from doubi.ui.pages import build_favorites_widgets

    assert callable(build_favorites_widgets)


def test_kind_constants_cover_all_five_kinds():
    from doubi.ui.pages.favorites import FAVORITE_KINDS, KIND_ROW_FIELDS

    kinds = [value for value, _label in FAVORITE_KINDS]
    assert kinds == ["favorites", "videos", "mix", "music", "series"]
    # 每一类都要有展示字段的取值路径，否则表格会静默渲染出空列。
    assert set(KIND_ROW_FIELDS) == set(kinds)
    for fields in KIND_ROW_FIELDS.values():
        assert fields["name"] and fields["id"]


def test_i18n_keys_exist_in_zh_cn_and_en():
    import json

    for locale, expected in (("zh_CN.json", "收藏"), ("en.json", "Favorites")):
        data = json.loads(
            (ROOT / "src" / "doubi" / "ui" / "locales" / locale).read_text(
                encoding="utf-8",
            ),
        )
        assert data["nav.favorites"] == expected


def test_main_window_wires_the_new_page():
    """main_window 必须建页 + 入导航 + 推配置——漏一步就是静默缺口。"""
    src = (ROOT / "src" / "doubi" / "ui" / "main_window.py").read_text(
        encoding="utf-8",
    )
    assert "build_favorites_widgets" in src
    assert "self.favorites_interface" in src
    assert 'tr("nav.favorites")' in src
    assert "self.favorites_interface._cfg = cfg" in src


# ---------------------------------------------------------------------------
# collect_favorites_async（CLI 核心，GUI 共用）
# ---------------------------------------------------------------------------


def test_collect_favorites_videos_without_id_raises_before_io():
    from doubi.cli.main import collect_favorites_async

    with pytest.raises(ValueError, match="collect_id"):
        asyncio.run(collect_favorites_async(kind="videos", collect_id=None))


def test_collect_favorites_unknown_kind_raises():
    from doubi.cli.main import collect_favorites_async

    with pytest.raises(ValueError, match="unknown favorites kind"):
        asyncio.run(collect_favorites_async(kind="nope"))


async def test_collect_favorites_dispatches_by_kind(monkeypatch):
    """5 个 kind 各自路由到正确的 webapi 方法（与 _FAVORITES_DISPATCH 对齐）。"""
    from doubi import cli
    from doubi.cli.main import collect_favorites_async

    calls: list[str] = []

    class FakeAPI:
        def __init__(self, *a, **kw):
            pass

    for kind, method in cli.main._FAVORITES_DISPATCH.items():
        async def _fake(*a, _method=method, **kw):
            calls.append(_method)
            return [{"kind": _method}]

        setattr(FakeAPI, method, _fake)

    monkeypatch.setattr(
        "doubi.platforms.douyin.webapi.DouyinWebAPI", FakeAPI,
    )
    for kind in cli.main._FAVORITES_DISPATCH:
        rows = await collect_favorites_async(
            kind=kind,
            collect_id="123" if kind == "videos" else None,
        )
        assert rows and rows[0]["kind"] == calls[-1]
    assert len(calls) == 5


# ---------------------------------------------------------------------------
# 页面行为（offscreen + mock 数据源）
# ---------------------------------------------------------------------------


def test_kind_switch_toggles_collect_id_row_visibility(page):
    # 页面本身没 show 过，isVisible 恒为 False；isHidden() 才反映
    # setVisible 的程序化状态（与祖先可见性无关）。
    page._kind_tabs.setCurrentItem("favorites")
    assert page._collect_id_input.isHidden() is True
    page._kind_tabs.setCurrentItem("videos")
    assert page._collect_id_input.isHidden() is False


def test_videos_kind_without_collect_id_never_fetches(page, monkeypatch):
    """缺 collects_id 时必须短路——不发请求、不切加载态。"""
    page._kind_tabs.setCurrentItem("videos")
    page._collect_id_input.setText("")
    called = []

    def _boom(*a, **kw):
        called.append(True)
        raise AssertionError("must not fetch")

    monkeypatch.setattr(page, "_run_async", _boom)
    page._on_refresh()
    assert not called
    # 停留在空态，而不是「加载中」的假象。
    assert page._stack.currentWidget() is page._empty_state


def test_no_cookie_file_shows_need_login_error_state(page, monkeypatch):
    """没有抖音 cookie 文件 → 引导态，不发网络请求。"""
    from doubi.platforms.douyin import auth as dy_auth

    monkeypatch.setattr(
        dy_auth, "default_cookie_path", lambda: Path("Z:/nonexistent/douyin.txt"),
    )
    def _boom(_coro):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(page, "_run_async", _boom)
    jumps = []
    page.set_open_settings_callback(lambda: jumps.append(1))
    page._on_refresh()
    assert page._stack.currentWidget() is page._error_state
    # 引导动作指向设置页（主窗口接线后可用）。
    page._error_state._action.click()
    assert jumps


def test_populate_table_maps_each_kind_columns(page):
    """5 类行的名称 / ID / 链接取值路径逐类 pin 死。"""
    page._kind_tabs.setCurrentItem("favorites")
    page._rows = [{"collect_name": "我的收藏夹", "collects_id": "C1"}]
    page._populate_table()
    assert page.table.item(0, 0).text() == "我的收藏夹"
    assert page.table.item(0, 1).text() == "C1"
    assert page.table.item(0, 2).text() == "收藏夹"

    page._kind_tabs.setCurrentItem("videos")
    page._rows = [{
        "aweme_id": "730", "desc": "一个视频",
        "share_url": "https://www.douyin.com/video/730",
    }]
    page._populate_table()
    assert page.table.item(0, 0).text() == "一个视频"
    assert page.table.item(0, 1).text() == "730"
    assert page.table.item(0, 3).text().endswith("/video/730")

    page._kind_tabs.setCurrentItem("mix")
    page._rows = [{"mix_name": "合集A", "mix_id": "M1"}]
    page._populate_table()
    assert page.table.item(0, 1).text() == "M1"

    page._kind_tabs.setCurrentItem("music")
    page._rows = [{"mc_name": "音乐B", "mc_id": "MC1"}]
    page._populate_table()
    assert page.table.item(0, 1).text() == "MC1"

    page._kind_tabs.setCurrentItem("series")
    page._rows = [{"series_name": "短剧C", "series_id": "S1"}]
    page._populate_table()
    assert page.table.item(0, 1).text() == "S1"


def test_drill_into_videos_fills_id_and_switches_kind(page):
    page._kind_tabs.setCurrentItem("favorites")
    page._rows = [{"collect_name": "夹", "collects_id": "C9"}]
    page._populate_table()
    # setCurrentItem 会触发 currentItemChanged → _on_kind_changed → 刷新；
    # 这里 mock 掉网络入口，只验证「切类 + 填 ID」两个副作用。
    page._run_async = lambda coro: coro.close()
    page._drill_into_videos(page._rows[0])
    assert page._current_kind() == "videos"
    assert page._collect_id_input.text() == "C9"


def test_context_menu_entries_per_kind(page):
    """menu 动作分叉表：favorites 下钻 / mix 整包 / videos 三件套 / 其余无。"""
    page.set_task_manager(object())  # 入队动作可用

    page._kind_tabs.setCurrentItem("favorites")
    entries = page._menu_actions_for({"collects_id": "C1"}, "favorites")
    assert entries == [("查看收藏夹视频", True)]
    assert page._menu_actions_for({}, "favorites") == [
        ("查看收藏夹视频", False),
    ]

    page._kind_tabs.setCurrentItem("mix")
    assert page._menu_actions_for({"mix_id": "M1"}, "mix") == [
        ("下载整个合集", True),
    ]

    page._kind_tabs.setCurrentItem("videos")
    entries = page._menu_actions_for(
        {"aweme_id": "730", "share_url": "https://www.douyin.com/video/730"},
        "videos",
    )
    assert [label for label, _e in entries] == [
        "下载", "复制链接", "在浏览器中打开",
    ]
    assert all(enabled for _label, enabled in entries)
    # 只有 aweme_id 也能合成直链（row_actions 的兜底行为），三个动作可用。
    assert page._menu_actions_for({"aweme_id": "730"}, "videos") == [
        ("下载", True), ("复制链接", True), ("在浏览器中打开", True),
    ]
    # 未接任务管理器时只有「下载」不可用。
    page._task_manager = None
    entries = page._menu_actions_for(
        {"aweme_id": "730", "share_url": "https://www.douyin.com/video/730"},
        "videos",
    )
    assert entries[0] == ("下载", False)
    assert entries[1] == ("复制链接", True)

    page._kind_tabs.setCurrentItem("music")
    assert page._menu_actions_for({"mc_id": "MC1"}, "music") == []
    page._kind_tabs.setCurrentItem("series")
    assert page._menu_actions_for({"series_id": "S1"}, "series") == []


# ---------------------------------------------------------------------------
# B 站收藏夹（0.4.1 平台切换层）
# ---------------------------------------------------------------------------


def test_bili_platform_constants():
    """平台 / B 站 kind 常量与路由键 pin 死——右键分叉按这些键走。"""
    from doubi.ui.pages.favorites import BILI_FAV_KINDS, FAVORITE_PLATFORMS

    assert FAVORITE_PLATFORMS == [("douyin", "抖音"), ("bilibili", "B站")]
    assert [k for k, _label in BILI_FAV_KINDS] == ["bili_folders", "bili_contents"]


def test_platform_switch_swaps_kind_tabs_and_clears_rows(page):
    """切平台必须互换 kind tabs 并清空旧行——两平台行结构不同。"""
    page._rows = [{"collect_name": "抖音旧行", "collects_id": "C1"}]
    page._platform_tabs.setCurrentItem("bilibili")
    assert page._kind_tabs.isHidden() is True
    assert page._bili_kind_tabs.isHidden() is False
    assert page._rows == []
    assert page._stack.currentWidget() is page._empty_state

    # 切回抖音：tabs 回归
    page._platform_tabs.setCurrentItem("douyin")
    assert page._kind_tabs.isHidden() is False
    assert page._bili_kind_tabs.isHidden() is True


def test_bili_id_row_visibility_and_placeholder(page):
    """B 站「收藏夹内容」才需要 fid；占位文案随平台变（collects_id vs fid）。"""
    page._platform_tabs.setCurrentItem("bilibili")
    page._bili_kind_tabs.setCurrentItem("bili_folders")
    assert page._collect_id_input.isHidden() is True

    page._bili_kind_tabs.setCurrentItem("bili_contents")
    assert page._collect_id_input.isHidden() is False
    assert "fid" in page._collect_id_label.placeholderText()

    page._platform_tabs.setCurrentItem("douyin")
    page._kind_tabs.setCurrentItem("videos")
    assert "collects_id" in page._collect_id_label.placeholderText()


def test_bili_contents_without_fid_never_fetches(page, monkeypatch):
    """B 站缺 fid 时必须短路——不发请求、不切加载态（与抖音 videos 同规）。"""
    page._platform_tabs.setCurrentItem("bilibili")
    page._bili_kind_tabs.setCurrentItem("bili_contents")
    page._collect_id_input.setText("")

    def _boom(_coro):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(page, "_run_async", _boom)
    page._on_refresh()
    assert page._stack.currentWidget() is page._empty_state


def test_no_bilibili_cookie_shows_need_login_state(page, monkeypatch):
    """没有 B 站 cookie 文件 → 引导态（文案指名 B站），不发网络请求。"""
    from doubi.platforms.bilibili import auth as bili_auth

    monkeypatch.setattr(
        bili_auth, "default_cookie_path",
        lambda: Path("Z:/nonexistent/bilibili.txt"),
    )

    def _boom(_coro):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(page, "_run_async", _boom)
    page._platform_tabs.setCurrentItem("bilibili")
    page._on_refresh()
    assert page._stack.currentWidget() is page._error_state
    assert "B站" in page._error_state._title.text() or "B站" in (
        page._error_state._subtitle.text()
    )


def test_bili_menu_forks_pinned(page):
    """B 站两类行的菜单分叉表 pin 死（纯函数，offscreen 可断言）。"""
    page._platform_tabs.setCurrentItem("bilibili")

    # 收藏夹行：下钻恒可用（有 fid）；整夹下载要 task_manager。
    folder = {"title": "我的收藏", "fid": "123"}
    page._task_manager = None
    assert page._menu_actions_for(folder, "bili_folders") == [
        ("查看收藏夹内容", True),
        ("下载整个收藏夹", False),
    ]
    page._task_manager = object()
    assert page._menu_actions_for(folder, "bili_folders") == [
        ("查看收藏夹内容", True),
        ("下载整个收藏夹", True),
    ]
    assert page._menu_actions_for({}, "bili_folders") == [
        ("查看收藏夹内容", False),
        ("下载整个收藏夹", False),
    ]

    # 内容行：与抖音 videos 同构三动作。
    content = {
        "title": "视频A", "bvid": "BV1abc",
        "share_url": "https://www.bilibili.com/video/BV1abc",
    }
    page._task_manager = object()
    entries = page._menu_actions_for(content, "bili_contents")
    assert [label for label, _e in entries] == [
        "下载", "复制链接", "在浏览器中打开",
    ]
    assert all(enabled for _label, enabled in entries)
    page._task_manager = None
    assert page._menu_actions_for(content, "bili_contents")[0] == ("下载", False)

    # 平台错位：抖音 kind 键在 B 站上下文 / 反之，都返回空（防走火）。
    page._bili_kind_tabs.setCurrentItem("bili_folders")
    assert page._menu_actions_for(folder, "favorites") == []
    page._platform_tabs.setCurrentItem("douyin")
    assert page._menu_actions_for(folder, "bili_folders") == []


def test_bili_rows_populate_table(page):
    """B 站两类的名称 / ID / 链接映射 pin 死。"""
    page._platform_tabs.setCurrentItem("bilibili")
    page._bili_kind_tabs.setCurrentItem("bili_folders")
    page._rows = [{"title": "我的收藏", "fid": "123", "media_count": 3}]
    page._populate_table()
    assert page.table.item(0, 0).text() == "我的收藏"
    assert page.table.item(0, 1).text() == "123"
    assert page.table.item(0, 2).text() == "B站收藏夹"
    assert page.table.item(0, 3).text() == ""

    page._bili_kind_tabs.setCurrentItem("bili_contents")
    page._rows = [{
        "title": "视频A", "bvid": "BV1abc",
        "share_url": "https://www.bilibili.com/video/BV1abc",
    }]
    page._populate_table()
    assert page.table.item(0, 0).text() == "视频A"
    assert page.table.item(0, 1).text() == "BV1abc"
    assert page.table.item(0, 2).text() == "B站收藏夹内容"
    assert page.table.item(0, 3).text().endswith("/video/BV1abc")


class TestBiliWebApiAdapters:
    """webapi 收藏适配器：纯函数离线测，不发网络。"""

    def test_adapt_fav_folder(self):
        from doubi.platforms.bilibili.webapi import BilibiliWebAPI

        row = BilibiliWebAPI._adapt_fav_folder(
            {"id": 123, "title": "默认收藏夹", "media_count": 7},
        )
        assert row == {
            "title": "默认收藏夹", "fid": "123", "media_count": 7,
            "kind": "bili_fav_folder", "platform": "bilibili",
        }

    def test_adapt_fav_resource_keeps_videos_only(self):
        from doubi.platforms.bilibili.webapi import BilibiliWebAPI

        video = BilibiliWebAPI._adapt_fav_resource(
            {"type": 2, "bvid": "BV1abc", "title": "t<em>kw</em>",
             "upper": {"name": "up", "mid": 42}},
        )
        assert video is not None
        assert video["bvid"] == "BV1abc"
        assert video["share_url"] == "https://www.bilibili.com/video/BV1abc"
        # <em> 高亮标签必须剥掉（搜索类接口同规）
        assert "em" not in video["title"]

        # type!=2（音频/课程/AI 稿）与缺 bvid 一律滤掉——列出来只会
        # 造出「下载必失败」的行。
        assert BilibiliWebAPI._adapt_fav_resource(
            {"type": 24, "bvid": "BV2", "title": "x"},
        ) is None
        assert BilibiliWebAPI._adapt_fav_resource({"type": 2, "bvid": ""}) is None

    def test_list_my_fav_folders_gates_on_login(self, monkeypatch):
        """nav 报未登录时 list-all 不得发起——直接空列表 + need_login。"""
        async def _drive():
            from doubi.platforms.bilibili import webapi

            class _FakeResp:
                def json(self):
                    return {"code": 0, "data": {"isLogin": False, "mid": 0}}

            class _FakeClient:
                async def get(self, *_a, **_kw):
                    return _FakeResp()

            api = webapi.BilibiliWebAPI(http_client=_FakeClient())
            sink: dict = {}
            rows = await api.list_my_fav_folders(error_sink=sink)
            assert rows == []
            assert sink["error"] == "need_login"

        asyncio.run(_drive())

    def test_list_my_fav_folders_happy_path(self, monkeypatch):
        """nav 登录 → list-all 请求带 up_mid → 适配行返回。"""
        async def _drive():
            from doubi.platforms.bilibili import webapi

            hits: list[str] = []

            class _FakeResp:
                def __init__(self, payload):
                    self._payload = payload

                def json(self):
                    return self._payload

            class _FakeClient:
                async def get(self, url, *_a, **_kw):
                    hits.append(url)
                    if "nav" in url:
                        return _FakeResp(
                            {"code": 0, "data": {"isLogin": True,
                                                 "mid": 42, "uname": "u"}},
                        )
                    return _FakeResp(
                        {"code": 0, "data": [
                            {"id": 1, "title": "A", "media_count": 2},
                            {"id": 2, "title": "B", "media_count": 0},
                        ]},
                    )

            api = webapi.BilibiliWebAPI(http_client=_FakeClient())
            rows = await api.list_my_fav_folders()
            assert len(rows) == 2
            assert rows[0]["fid"] == "1" and rows[0]["title"] == "A"
            assert any("up_mid=42" in u for u in hits)

        asyncio.run(_drive())

    def test_list_my_fav_folders_dict_payload(self, monkeypatch):
        """0.5.2 真实载荷回归：list-all 的 data 改成 ``{"count", "list"}``。

        实测（2026-12，B 站线上）data 已从裸数组变为
        ``{"count": 9, "list": [...]}``。旧实现直接迭代 dict——迭代得到
        键名字符串，全被 ``isinstance(raw, dict)`` 滤掉，9 个收藏夹静默
        变 0 行（GUI 显示「暂无内容」且无任何 error）。本用例 pin 住：
        新形状必须正常出 9 行，与旧形状（bare list）双兼容。
        """
        async def _drive():
            from doubi.platforms.bilibili import webapi

            class _FakeResp:
                def __init__(self, payload):
                    self._payload = payload

                def json(self):
                    return self._payload

            class _FakeClient:
                async def get(self, url, *_a, **_kw):
                    if "nav" in url:
                        return _FakeResp(
                            {"code": 0, "data": {"isLogin": True,
                                                 "mid": 42, "uname": "u"}},
                        )
                    return _FakeResp(
                        {"code": 0, "message": "OK", "data": {
                            "count": 2, "list": [
                                {"id": 292372640, "fid": 2923726,
                                 "title": "默认收藏夹", "media_count": 107},
                                {"id": 3688286140, "fid": 36882861,
                                 "title": "考研", "media_count": 21},
                            ],
                        }},
                    )

            api = webapi.BilibiliWebAPI(http_client=_FakeClient())
            rows = await api.list_my_fav_folders()
            assert len(rows) == 2
            # media_id 仍取 ``id`` 字段（实测 fid 字段查不到 resource）。
            assert rows[0]["fid"] == "292372640"
            assert rows[0]["title"] == "默认收藏夹"
            assert rows[0]["media_count"] == 107

        asyncio.run(_drive())


# ---------------------------------------------------------------------------
# 0.5.1 缺陷修复回归（收藏功能专项）
#
# 这些用例 pin 住的是**真实载荷**下的行为：字段名取自平台实际返回
# （``collects_name`` / ``aweme_info`` 包装），而不是夹具里手写的
# 理想化 key——旧实现就是在「夹具好看、真实数据空白」上翻的车。
# ---------------------------------------------------------------------------


class TestFavoritesRealPayload:
    """真实平台载荷下的表格渲染。"""

    def test_collects_name_column_not_blank(self, page):
        """抖音收藏夹的真实字段是 ``collects_name``。

        旧实现只认 ``collect_name``，于是**名称列整列空白**——用户
        看到的是一列 ID 和一列空标题，完全不知道哪个收藏夹是哪个。
        """
        page._kind_tabs.setCurrentItem("favorites")
        page._rows = [{
            "collects_id": "C1",
            "collects_name": "我的收藏夹1",
            "video_count": 42,
        }]
        page._populate_table()
        assert page.table.item(0, 0).text() == "我的收藏夹1"
        assert page.table.item(0, 1).text() == "C1"

    def test_legacy_collect_name_still_accepted(self, page):
        """旧键保留兜底——其他端点变体不该因此渲染空白。"""
        page._kind_tabs.setCurrentItem("favorites")
        page._rows = [{"collect_name": "旧键收藏夹", "collects_id": "C2"}]
        page._populate_table()
        assert page.table.item(0, 0).text() == "旧键收藏夹"

    def test_wrapped_video_row_enables_download_actions(self, page):
        """被 ``aweme_info`` 包装的视频行仍要有 ID / 链接 / 可用动作。

        平台有时把 aweme 装在信封里。解包发生在 webapi 层（见
        ``test_douyin_favorites.py``），GUI 拿到的是已解包的行；这条
        用例锁住「解包后 GUI 必须识别得出直链」。
        """
        page._kind_tabs.setCurrentItem("videos")
        page._rows = [{
            "aweme_id": "730",
            "desc": "一个视频",
            "share_url": "https://www.douyin.com/video/730",
        }]
        page._populate_table()
        assert page.table.item(0, 0).text() == "一个视频"
        assert page.table.item(0, 1).text() == "730"
        assert page.table.item(0, 3).text().endswith("/video/730")

        page.set_task_manager(object())
        entries = page._menu_actions_for(page._rows[0], "videos")
        assert entries == [
            ("下载", True), ("复制链接", True), ("在浏览器中打开", True),
        ]


class TestFavoritesStateHygiene:
    """状态卫生：切类型 / 切平台 / 并发响应的正确性。"""

    def test_switch_kind_clears_previous_rows(self, page):
        """切类型必须清旧表——两类行结构不同，留着会让右键走火。"""
        page._kind_tabs.setCurrentItem("favorites")
        page._rows = [{"collects_name": "抖音收藏夹", "collects_id": "C1"}]
        page._populate_table()

        page._kind_tabs.setCurrentItem("mix")
        assert page._rows == []
        assert page.table.rowCount() == 0

    def test_switch_kind_refreshes_even_when_previous_result_was_empty(
        self, logged_in_page, monkeypatch,
    ):
        """上一类是**空结果**时，切类型也必须重新拉取。

        旧实现看 ``self._rows`` 是否非空，空结果时切类型**静默无反应**
        ——用户按了刷新、拿到空列表，切到别的类型却什么都没发生。
        """
        logged_in_page._has_loaded = True
        logged_in_page._rows = []          # 上一类是空结果
        calls = []
        logged_in_page._run_async = lambda coro: (calls.append(1), coro.close())

        logged_in_page._kind_tabs.setCurrentItem("mix")
        assert len(calls) == 1

    def test_switch_kind_before_any_load_does_not_fetch(self, page, monkeypatch):
        """从未加载过时切类型不应发请求——没有数据就没有可换的东西。"""
        calls = []
        page._run_async = lambda coro: (calls.append(1), coro.close())

        page._kind_tabs.setCurrentItem("mix")
        assert not calls

    def test_switch_platform_clears_collect_id_input(self, page):
        """切平台必须清空 ID 输入框。

        抖音的 ``collects_id`` 与 B 站的 ``fid`` 是两套命名空间；
        留着旧值会让用户拿抖音 ID 去查 B 站收藏夹——请求能发出去，
        但结果必然是错的，而且没有报错提示。
        """
        page._collect_id_input.setText("C9-douyin")
        page._platform_tabs.setCurrentItem("bilibili")
        assert page._collect_id_input.text() == ""

    def test_switch_platform_keeps_platform_specific_empty_hint(self, page):
        """切平台后空态文案要跟着换（B 站要提示先登录）。"""
        page._platform_tabs.setCurrentItem("bilibili")
        assert "B 站" in page._empty_state._subtitle.text()

    def test_drill_down_fires_single_request(self, logged_in_page, monkeypatch):
        """下钻收藏夹只能发**一次**请求。

        ``setCurrentItem`` 本身会触发一次刷新，旧代码在切换之后又显式
        调一次 ``_on_refresh``——同一份数据连发两个请求，慢的那个响应
        还能把新状态盖掉。
        """
        logged_in_page._has_loaded = True
        logged_in_page._kind_tabs.setCurrentItem("favorites")
        logged_in_page._rows = [{"collects_name": "夹", "collects_id": "C9"}]

        calls = []
        logged_in_page._run_async = lambda coro: (calls.append(1), coro.close())

        logged_in_page._drill_into_videos(logged_in_page._rows[0])
        assert logged_in_page._current_kind() == "videos"
        assert logged_in_page._collect_id_input.text() == "C9"
        assert len(calls) == 1

    def test_drill_down_bili_fires_single_request(self, logged_in_page, monkeypatch):
        """B 站下钻同样只能发一次请求。"""
        logged_in_page._has_loaded = True
        logged_in_page._platform_tabs.setCurrentItem("bilibili")
        logged_in_page._bili_kind_tabs.setCurrentItem("bili_folders")
        logged_in_page._rows = [{"title": "我的收藏", "fid": "123"}]

        calls = []
        logged_in_page._run_async = lambda coro: (calls.append(1), coro.close())

        logged_in_page._drill_into_bili_contents(logged_in_page._rows[0])
        assert logged_in_page._current_kind() == "bili_contents"
        assert logged_in_page._collect_id_input.text() == "123"
        assert len(calls) == 1


class TestFavoritesLoginHint:
    """登录态失效的引导（抖音侧此前完全丢失该提示）。"""

    def test_douyin_need_login_hint_reaches_gui(self, page, monkeypatch):
        """抖音侧必须把 ``hint=need_login`` 透传给 GUI。

        旧实现没给 ``collect_favorites_async`` 传 ``error_sink``，平台
        回 401 时这个提示被丢在门外，用户只看到「暂无内容」——而真相
        是登录过期了，该去设置页重新登录。
        """
        import doubi.cli.main as cli

        seen: dict = {}

        async def _fake_collect(**kwargs):
            seen.update(kwargs)
            sink = kwargs.get("error_sink")
            if sink is not None:
                sink["hint"] = "need_login"
                sink["reason"] = "HTTP 401"
            return []

        monkeypatch.setattr(cli, "collect_favorites_async", _fake_collect)
        page._run_async = lambda coro: coro.close()

        asyncio.run(page._run_favorites("favorites", "", page._refresh_seq))
        assert seen.get("error_sink") is not None
        assert page._stack.currentWidget() is page._error_state
        assert "抖音" in page._error_state._title.text()

    def test_douyin_empty_result_without_hint_is_empty_state(self, page, monkeypatch):
        """没有 need_login 提示的空结果 → 空态，不是错误态。"""
        import doubi.cli.main as cli

        async def _fake_collect(**kwargs):
            return []

        monkeypatch.setattr(cli, "collect_favorites_async", _fake_collect)
        page._run_async = lambda coro: coro.close()

        asyncio.run(page._run_favorites("favorites", "", page._refresh_seq))
        assert page._stack.currentWidget() is page._empty_state


class TestFavoritesStaleResponse:
    """并发响应：旧响应不得盖掉新数据。"""

    def test_stale_response_is_discarded(self, page, monkeypatch):
        """过期代次的响应必须整体丢弃（不写表格、不改状态）。"""
        page._refresh_seq = 5
        assert page._stale(4) is True
        assert page._stale(5) is False

    def test_blocked_refresh_does_not_invalidate_inflight_request(self, logged_in_page):
        """被守卫挡下的刷新**不得**作废在飞的那一轮。

        代次只在**真正派发**时自增。若在守卫之前就自增，用户切到一个
        缺 ID 的类型（比如抖音「收藏夹视频」没填 ID），会把上一轮已经
        成功拿到的数据判成过期丢掉——白拉一次。
        """
        logged_in_page._refresh_seq = 3
        logged_in_page._kind_tabs.setCurrentItem("videos")
        logged_in_page._collect_id_input.setText("")     # 缺 ID → 守卫拦下
        logged_in_page._on_refresh()
        # 守卫拦下：没有派发 → 代次不变 → 在飞的那轮（seq=3）仍然有效
        assert logged_in_page._refresh_seq == 3
        assert logged_in_page._stale(3) is False

    def test_dispatched_refresh_invalidates_previous(self, logged_in_page):
        """真正派发的新一轮 → 上一轮作废。"""
        logged_in_page._has_loaded = True
        logged_in_page._refresh_seq = 3
        logged_in_page._run_async = lambda coro: coro.close()
        logged_in_page._on_refresh()
        assert logged_in_page._refresh_seq == 4
        assert logged_in_page._stale(3) is True
        assert logged_in_page._stale(4) is False

    def test_finish_load_alone_does_not_mark_page_as_loaded(self, page):
        """只有收尾（没派发）不算「本页用过」。

        判据落在**派发处**而不是收尾处：拉取失败（未登录 / 断网）也算
        「用户已经用过这一页」，切类型理应重新拉一次，而不是停在空态。
        """
        assert page._has_loaded is False
        page._finish_load([], kind_names={})
        assert page._has_loaded is False   # 只收尾没派发 → 不算

    def test_failed_load_still_counts_as_used(self, logged_in_page):
        """派发后失败（未登录 / 断网）也算「本页用过」→ 切类型会重试。

        走真实的 ``_on_refresh`` → ``_run_favorites`` 路径：请求真的发起、
        真的抛错。失败不撤销「本页用过」这个事实——用户确实按过刷新，
        换类型就该换数据。

        ``collect_favorites_async`` 被换成本地抛错的桩，**不联网**。
        这里让 ``_run_async`` 真跑协程（桩在发请求前就抛错）。
        """
        import asyncio

        import doubi.cli.main as cli

        async def _boom(**kwargs):
            raise RuntimeError("network down")

        orig = cli.collect_favorites_async
        cli.collect_favorites_async = _boom
        try:
            logged_in_page._has_loaded = False
            logged_in_page._run_async = lambda coro: asyncio.run(coro)
            logged_in_page._on_refresh()
        finally:
            cli.collect_favorites_async = orig

        # 派发已经发生（代次自增）→ 本页算用过
        assert logged_in_page._refresh_seq == 1
        assert logged_in_page._has_loaded is True
        # 失败被转成错误态，而不是把异常抛到调用方
        assert logged_in_page._stack.currentWidget() is logged_in_page._error_state

    def test_out_of_order_response_cannot_overwrite_newer_data(
        self, logged_in_page,
    ):
        """后发起的响应先回来时，先发起的那个后到也不能盖掉新数据。

        真实并发场景：用户连按两次刷新（或切类型触发了新的一轮），
        两个请求在飞。先发起的那个**后**回来——它带的是旧数据，
        必须被代次判定作废。
        """
        logged_in_page._has_loaded = True

        # 第一轮派发
        logged_in_page._on_refresh()
        first_seq = logged_in_page._refresh_seq
        # 第二轮派发（用户又按了一次刷新）
        logged_in_page._on_refresh()
        second_seq = logged_in_page._refresh_seq

        assert first_seq == 1 and second_seq == 2
        # 第一轮的响应此刻才回来 —— 已被代次判定为过期
        assert logged_in_page._stale(first_seq) is True
        assert logged_in_page._stale(second_seq) is False

    def test_response_from_old_context_cannot_land_under_new_tab(
        self, logged_in_page,
    ):
        """切类型后，上一类的在飞响应**不得**写进新类型的表格。

        这是代次管不了的洞：切到缺 ID 的类型时，守卫拦下刷新 →
        **没有派发** → 代次不变 → 上一类的响应落地时「代次仍然匹配」，
        于是「收藏夹」的行被写进「收藏夹视频」tab——正是本次修复要消灭
        的「错位 record」。上下文令牌（``platform:kind``）按上下文判定，
        不受「有没有派发」影响。
        """
        import doubi.cli.main as cli

        async def _fake_collect(**kwargs):
            return [{"collects_id": "C1", "collects_name": "我的收藏夹1"}]

        captured: list = []
        logged_in_page._run_async = lambda coro: captured.append(coro)

        orig = cli.collect_favorites_async
        cli.collect_favorites_async = _fake_collect
        try:
            # 1) 在「收藏夹」页发起一轮请求（还在飞）
            logged_in_page._kind_tabs.setCurrentItem("favorites")
            logged_in_page._on_refresh()
            assert len(captured) == 1

            # 2) 切到「收藏夹视频」——没填 ID → 守卫拦下，不会派发新请求
            logged_in_page._kind_tabs.setCurrentItem("videos")
            logged_in_page._collect_id_input.setText("")
            logged_in_page._on_refresh()
            assert len(captured) == 1      # 确实没有派发第二轮

            # 3) 上一轮（收藏夹）的响应此刻才回来
            asyncio.run(captured[0])
        finally:
            cli.collect_favorites_async = orig

        # 旧上下文的行不得落到新 tab 下
        assert logged_in_page._rows == []
        assert logged_in_page._current_kind() == "videos"

    def test_context_token_tracks_platform_and_kind(self, logged_in_page):
        """上下文令牌 = ``platform:kind``，切平台 / 切类型都会变。"""
        assert logged_in_page._context_token() == "douyin:favorites"
        logged_in_page._kind_tabs.setCurrentItem("mix")
        assert logged_in_page._context_token() == "douyin:mix"
        logged_in_page._platform_tabs.setCurrentItem("bilibili")
        assert logged_in_page._context_token() == "bilibili:bili_folders"

    def test_drill_down_when_cookie_missing_does_not_double_fetch(
        self, logged_in_page, monkeypatch,
    ):
        """未登录时下钻收藏夹不得连发两次请求。

        cookie 守卫会把切 tab 触发的刷新挡下来（不派发 → 代次不变），
        这时下钻处必须**只补一次**刷新，不能补两次。
        """
        monkeypatch.setattr(logged_in_page, "_resolve_douyin_cookies", lambda: None)
        logged_in_page._has_loaded = True
        logged_in_page._kind_tabs.setCurrentItem("favorites")
        logged_in_page._rows = [{"collects_name": "夹", "collects_id": "C9"}]

        calls = []
        logged_in_page._run_async = lambda coro: (calls.append(1), coro.close())

        logged_in_page._drill_into_videos(logged_in_page._rows[0])
        assert logged_in_page._current_kind() == "videos"
        assert logged_in_page._collect_id_input.text() == "C9"
        # 未登录 → 两轮都被守卫拦下 → 一次请求都不该发
        assert not calls
