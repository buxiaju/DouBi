"""Settings page — runtime config knobs (M5.1) + 账号 (M5.3).

Adds proxy / concurrency / theme over the M5 skeleton, and a 账号
card that surfaces the current login state of B 站 and 抖音 with
one-click entry points to the QR / browser login dialogs and to
cookie file import.

Save writes ``~/.doubi/config.yml`` (the same file the CLI reads),
so GUI-set values carry over to CLI / REST / MCP runs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

logger = logging.getLogger("doubi.ui.pages.settings")


# ---------------------------------------------------------------------------
# 账号自动刷新总开关
# ---------------------------------------------------------------------------

#: 是否允许「启动后自动刷账号状态」。生产恒为 True；无头测试 / CI 关掉它。
_ACCOUNT_REFRESH_ENABLED = True


def set_account_refresh_enabled(enabled: bool) -> None:
    """开关账号状态自动刷新（0.3.3 新增）。

    生产代码不会调用它——存在的唯一理由是让无头测试能关掉设置页构造时
    那个 50ms 延迟首刷。原因：

    * 那条路径会 ``asyncio.run(_refresh_account_status_async())``，进而
      真打 ``api.bilibili.com/x/web-interface/nav`` 与抖音的登录态接口；
    * 更麻烦的是它由 ``QTimer.singleShot`` 排队，会在**构造它的用例之后**
      的任意一次 ``processEvents()`` 里才执行——于是「哪个用例被记为联网」
      完全取决于运行顺序，排查时会一路误导到不相干的文件上。
    """
    global _ACCOUNT_REFRESH_ENABLED
    _ACCOUNT_REFRESH_ENABLED = bool(enabled)


# ---------------------------------------------------------------------------
# Module-level helper used by login dialogs to refresh the parent page
# ---------------------------------------------------------------------------


def _refresh_account_status_external(host) -> None:
    """Best-effort: find a :class:`SettingsPage` somewhere in the tree
    and ask it to refresh its account status block."""
    try:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            return
        if host is None:
            return
        page = _find_settings_page(host)
        if page is not None and hasattr(page, "_refresh_account_status"):
            page._refresh_account_status()
    except Exception:   # noqa: BLE001
        logger.debug("refresh account status failed", exc_info=True)


def _spawn_account_refresh(page) -> None:
    """排一次账号状态刷新；没有可用 loop 时退化为同步跑一次。

    全部 6 个触发点（构造后的延迟首刷 + 刷新按钮 / 两种扫码登录 / 两种
    Cookie 导入）都走这里，避免「有的地方有兜底、有的地方没有」。

    两个刻意的实现选择：

    * 判别用 ``asyncio.ensure_future`` 而不是 ``asyncio.get_running_loop()``
      ——两者判的不是同一件事。qasync 启动瞬间的 loop 处于「已 set 但
      尚未 run」，``ensure_future`` 认它（能正常排进去），
      ``get_running_loop()`` 不认。若误判成「没有 loop」改走
      ``asyncio.run``，那个临时 loop 收尾时会把 current loop 清成 None，
      此后所有 ``ensure_future`` 调用都会开始抛 RuntimeError。
    * 判别失败时必须显式 ``coro.close()``。协程对象在调用点就已构造出来，
      不关掉它既不会被执行也不会被 await，GC 时抛
      ``RuntimeWarning: coroutine ... was never awaited``——而那条被丢掉
      的协程正是本该完成的账号状态刷新（测试输出里就是这么冒出来的）。

    0.3.3：加了「有 Cookie 文件才联网」的短路，但**还不够**——本机
    ``~/.doubi/cookies/`` 下确实存在 Cookie 文件，照样会打
    api.bilibili.com / www.douyin.com。所以再给一个显式的全局开关
    ``set_account_refresh_enabled(False)``，供无头测试环境关掉这条
    「启动后自动联网」的路径（见 :func:`set_account_refresh_enabled`）。
    """
    if not _ACCOUNT_REFRESH_ENABLED:
        return
    coro = page._refresh_account_status_async()
    try:
        asyncio.ensure_future(coro)
        return
    except RuntimeError:
        pass
    coro.close()
    logger.debug("no event loop, falling back to sync account refresh")
    try:
        # 同步跑一次：阻塞到完成。账号状态晚一点刷新不影响 UI 启动。
        asyncio.run(page._refresh_account_status_async())
    except Exception:   # noqa: BLE001
        logger.debug("sync account refresh failed", exc_info=True)


def _find_settings_page(widget):
    """从 ``widget`` 出发找到设置页。

    不能按 objectName 找：``SettingsPage.__init__`` 设的是 ``settingsPage``，
    但 ``main_window`` 加进导航时会覆写成 ``settingsInterface``，
    按名字找会永远返回 None，登录完账号状态就静默不刷新。
    这里改成按能力识别（有 ``_refresh_account_status`` 就是它），
    先沿父链上溯——登录对话框的 host 通常是设置页的子控件。
    """
    from PySide6.QtWidgets import QWidget

    def _is_page(candidate) -> bool:
        return callable(getattr(candidate, "_refresh_account_status", None))

    node = widget
    while node is not None:
        if _is_page(node):
            return node
        node = node.parent()

    if isinstance(widget, QWidget):
        for child in widget.findChildren(QWidget):
            if _is_page(child):
                return child
    return None


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------


def build_settings_widgets():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtCore import Signal as pyqtSignal
    from PySide6.QtWidgets import (
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QScrollArea,
        QSizePolicy,
        QVBoxLayout,
        QWidget,
    )
    from qfluentwidgets import (
        CardWidget,
        ComboBox,
        LineEdit,
        PrimaryPushButton,
        PushButton,
        StrongBodyLabel,
        SwitchButton,
        TableWidget,
    )

    from ...core.config import DEFAULT_CONFIG_PATH, load_config
    from ...core.diagnostics import build_diagnostic_bundle
    from ...ui.auth_actions import (
        LoginStatus,
        bilibili_status,
        douyin_status,
        import_bilibili_cookies,
        import_douyin_cookies,
    )
    from ..feedback import toast_error, toast_success, toast_warning
    from ..theme import (
        SPACE_LG,
        SPACE_MD,
        SPACE_SM,
        SPACE_XL,
        SPACE_XS,
        body_qss,
        current_theme_name,
        heading_qss,
        muted_qss,
        resolve_theme,
        set_theme,
        subscribe_theme,
        theme_labels,
        theme_names,
        token,
    )
    from ..widgets import build_page_header, build_section_divider

    class SettingsPage(QWidget):
        # 保存后通知主窗口把 prompt_before_download 推到 parse_page。
        # 现在所有字段经 configSaved 广播后都会被页面重新持有，这个
        # 信号保留是因为 parse_page 对该字段还有独立的开关 UI 联动。
        promptBeforeDownloadChanged = pyqtSignal(bool)
        # 保存后通知主窗口把嗅探配置推到 parse_page（解析按钮的
        # 「嗅探中… (Ns)」文案要用到 N），载荷是 ``(enabled, duration_sec)``。
        sniffConfigChanged = pyqtSignal(bool, int)
        # 保存成功后广播整份刷新的 AppConfig。各页面持有的是构造时
        # load_config 出来的独立快照，不广播的话 parse/search/hot/history
        # 会一直用旧值——「下次下载生效」就变成了「重启才生效」。
        # 载荷是 settings 页刷新后的同一 AppConfig 实例，页面直接
        # ``self._cfg = cfg`` 即可（对象共享，后续保存自动跟随）。
        configSaved = pyqtSignal(object)

        def __init__(self, parent: Optional[QWidget] = None):
            super().__init__(parent)
            self.setObjectName("settingsPage")
            self._cfg = load_config(None)
            self._bili_status: Optional[LoginStatus] = None
            self._douyin_status: Optional[LoginStatus] = None
            # 反向同步时用来抑制信号回环：主题下拉被程序改动时
            # 不应该再触发一次 set_theme。
            self._syncing_theme = False
            # 0.3.7：快捷键速查卡片的 provider。主窗口构造后注入；
            # 注入前 settings 页能正常 build（卡片区放一个占位），注入
            # 后 rebuild 卡片区填入真实快捷键。
            self._shortcuts_mgr = None
            self._build_ui()
            self._load_from_cfg()
            self.theme.currentIndexChanged.connect(self._on_theme_combo_changed)
            # SwitchButton 没有「用户主动切换」与「程序改值」的区分——直接
            # 连它自身的 checkedChanged 信号就够了，程序改值时不会跑
            # 回调（加载在构造时就完成，那时还没 connect）。
            self.prompt_before_download.checkedChanged.connect(
                self.promptBeforeDownloadChanged.emit
            )
            # 别处（导航栏主题按钮、CLI）切换主题时，下拉框跟着走。
            subscribe_theme(self, self._sync_theme_combo)
            # ---- P1-3 自动保存 ----
            # 任意控件改动后 500ms 自动写回 config.yml，不再依赖「保存」
            # 按钮（按钮保留，改名「立即保存」用于强制写一次 + 完整提示）。
            # arm 放在 __init__ 末尾是关键：_build_ui / _load_from_cfg 里
            # 的程序化 setChecked / _set_combo / setCurrentIndex 都发生在
            # arm 之前，不会触发启动期的一次多余落盘。
            self._auto_save_armed = False
            # 最近一次写盘是否改了语言（语言是唯一需要重启才全界面
            # 生效的字段），由 _write_config 设置、保存入口消费。
            self._language_changed = False
            self._save_timer = QTimer(self)
            self._save_timer.setSingleShot(True)
            self._save_timer.setInterval(500)
            self._save_timer.timeout.connect(self._auto_save)
            self._wire_auto_save()
            self._auto_save_armed = True
            # Populate the account block asynchronously
            QTimer.singleShot(50, lambda: _spawn_account_refresh(self))

        # ---------------------------------------------------------- UI

        def _build_ui(self):
            PageHeader = build_page_header()
            build_section_divider()

            outer = QVBoxLayout(self)
            outer.setContentsMargins(SPACE_XL, SPACE_LG, SPACE_XL, SPACE_LG)
            outer.setSpacing(SPACE_LG)

            # ---- 页头 ----
            self._header = PageHeader(self)
            self._header.set_title("设置")
            self._header.set_subtitle(
                "改动会自动保存；部分选项（如语言）需要重启应用后生效。"
            )
            # 主 CTA：设置页唯一的实心按钮，挂在页头动作槽
            self.save_btn = PrimaryPushButton("立即保存", self)
            self.save_btn.setFixedWidth(120)
            self.save_btn.clicked.connect(self._on_save)
            self._header.add_action(self.save_btn)
            outer.addWidget(self._header)

            # ---- 滚动区（容纳下面的多张卡） ----
            # 用 SmoothScrollArea 而非裸 QScrollArea：设置页 10 张卡
            # 总高 ~1900px，远超视口，纵向滚动条必须可见——否则用户
            # 只能滚轮盲滚，不知道下面还有没有内容（下载页隐藏滚动条
            # 是因为列表短、卡片行自带对齐，设置页不适用）。
            from qfluentwidgets import SmoothScrollArea
            self._body_scroll = SmoothScrollArea(self)
            self._body_scroll.setWidgetResizable(True)
            self._body_scroll.setFrameShape(QScrollArea.NoFrame)
            self._body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self._body_scroll.setStyleSheet(
                "QScrollArea { background: transparent; border: none; }"
            )
            self._body_scroll.viewport().setStyleSheet(
                "background: transparent;"
            )

            body = QWidget(self._body_scroll)
            body.setStyleSheet("background: transparent;")
            body.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(SPACE_LG)

            # ---- 1) 账号卡（最高优先级：没登录就啥都干不了） ----
            self.account_card = self._build_account_card()
            body_layout.addWidget(self.account_card)

            # ---- 2) 下载卡（使用频率最高：改保存目录 / 画质都在这） ----
            # 行为偏好（下载前询问 / 剪贴板 / 完成通知）也在本卡——它们
            # 都是「下载」语义，之前放在「主题与外观」卡里是分组错位。
            self._download_card = self._build_card(
                "下载",
                "视频保存到哪里、以什么画质和格式下载",
            )
            download_form = QFormLayout(self._download_card["body"])
            download_form.setVerticalSpacing(SPACE_MD)
            download_form.setHorizontalSpacing(SPACE_LG)
            download_form.setContentsMargins(0, 0, 0, 0)

            self.output_root = LineEdit(self._download_card["body"])
            self.output_root.setPlaceholderText(r"如 D:\Downloads（默认 ./Downloaded）")
            # 浏览按钮：手输绝对路径对普通用户不友好——点一下选目录，
            # 选完回填输入框（仍可手改，两条路等价）。
            self.output_root_browse_btn = PushButton("浏览…", self._download_card["body"])
            self.output_root_browse_btn.setFixedWidth(80)
            self.output_root_browse_btn.clicked.connect(self._on_browse_output_root)
            output_root_row = QHBoxLayout()
            output_root_row.setContentsMargins(0, 0, 0, 0)
            output_root_row.setSpacing(SPACE_SM)
            output_root_row.addWidget(self.output_root, 1)
            output_root_row.addWidget(self.output_root_browse_btn, 0)
            output_root_holder = QWidget(self._download_card["body"])
            output_root_holder.setStyleSheet("background: transparent;")
            output_root_holder.setLayout(output_root_row)

            self.filename_template = LineEdit(self._download_card["body"])
            self.filename_template.setPlaceholderText("留空用默认命名（视频标题）")
            self.container = ComboBox(self._download_card["body"])
            self.container.addItems(["mp4", "mkv"])
            self.max_quality = ComboBox(self._download_card["body"])
            self.max_quality.addItems(["best", "8k", "4k", "1080p", "720p", "480p"])

            download_form.addRow("保存位置", output_root_holder)
            download_form.addRow("文件命名规则", self.filename_template)

            # 命名规则帮助行：模板变量对普通用户是黑盒。默认只显示一句
            # 人话说明 + 「可用变量」链接；点开才展示变量表和示例。
            self._naming_hint = QLabel(
                "默认按「视频标题」命名文件。想自定义时可用标题、作者等变量组合。",
                self._download_card["body"],
            )
            self._naming_hint.setStyleSheet(muted_qss())
            self._naming_hint.setWordWrap(True)
            download_form.addRow("", self._naming_hint)

            self._naming_detail_toggle = PushButton("可用变量", self._download_card["body"])
            self._naming_detail_toggle.setFlat(True)
            self._naming_detail_toggle.setFixedWidth(88)
            self._naming_detail_toggle.setStyleSheet(muted_qss())
            self._naming_detail_toggle.setCursor(Qt.PointingHandCursor)
            self._naming_detail_toggle.setCheckable(True)
            self._naming_detail_toggle.toggled.connect(self._on_naming_detail_toggle)

            self._naming_detail = QLabel(self._download_card["body"])
            self._naming_detail.setWordWrap(True)
            self._naming_detail.setVisible(False)
            naming_help_col = QVBoxLayout()
            naming_help_col.setContentsMargins(0, 0, 0, 0)
            naming_help_col.setSpacing(SPACE_XS)
            naming_help_col.addWidget(self._naming_detail_toggle, 0, Qt.AlignLeft)
            naming_help_col.addWidget(self._naming_detail)
            naming_help_holder = QWidget(self._download_card["body"])
            naming_help_holder.setStyleSheet("background: transparent;")
            naming_help_holder.setLayout(naming_help_col)
            download_form.addRow("", naming_help_holder)
            download_form.addRow("视频格式", self.container)
            download_form.addRow("清晰度上限", self.max_quality)

            # 附加内容 sidecar：CLI 有 --nfo/--danmaku/--subtitles，搬运链
            # （_build_options → 引擎）早已全通，唯独 GUI 一直没有入口——
            # 用户只能手改 config.yml，属于「静默失效开关」的 GUI 变体。
            # 补齐三端对齐的最后一块。默认值都来自 AppConfig（默认关）。
            self.write_nfo = SwitchButton(self._download_card["body"])
            download_form.addRow("同时保存 NFO 媒体信息文件", self.write_nfo)
            self.write_danmaku = SwitchButton(self._download_card["body"])
            download_form.addRow("同时保存弹幕", self.write_danmaku)
            self.write_subtitles = SwitchButton(self._download_card["body"])
            download_form.addRow("同时保存字幕", self.write_subtitles)
            download_form.addRow(build_section_divider()(self._download_card["body"]))

            # ---- 下载行为（与本卡配置用分隔线隔开）----

            # GUI 行为偏好：是否在解析页点下载时先弹选项对话框。
            # 默认 False——「点一下就走」是绝大多数用户的心智模型。
            self.prompt_before_download = SwitchButton(self._download_card["body"])
            download_form.addRow("下载前逐个确认选项", self.prompt_before_download)

            # 剪贴板监听：解析页轮询剪贴板，复制已知平台链接自动填入。
            # 默认关——自动抢粘贴对部分用户是惊扰，要用的人自己开。
            self.clipboard_watch = SwitchButton(self._download_card["body"])
            download_form.addRow("复制链接后自动填入解析页", self.clipboard_watch)

            # 下载完成通知：控制 Windows toast 的触发场景。
            # 三个档位映射到 AppConfig.notify_on_completion：
            #   "成功完成"     → "success"  (推荐；失败有 GUI 弹窗)
            #   "成功 + 失败"  → "all"
            #   "全部完成后弹一次" → "summary"
            # tray.py 用同一份配置来决定要不要 showMessage。
            self.notify_on_completion = ComboBox(self._download_card["body"])
            self._NOTIFY_LABELS = (
                "下载成功时",
                "下载成功或失败时",
                "全部任务结束后汇总一次",
            )
            self._NOTIFY_VALUES = ("success", "all", "summary")
            self.notify_on_completion.addItems(list(self._NOTIFY_LABELS))
            self._notify_combo_set(self._cfg.notify_on_completion)
            download_form.addRow("完成通知时机", self.notify_on_completion)

            body_layout.addWidget(self._download_card["widget"])

            # ---- 3) 网络卡 ----
            self._network_card = self._build_card(
                "网络",
                "代理、同时下载的任务数、单任务并发分片数和下载速度限制",
            )
            net_form = QFormLayout(self._network_card["body"])
            net_form.setVerticalSpacing(SPACE_MD)
            net_form.setHorizontalSpacing(SPACE_LG)
            net_form.setContentsMargins(0, 0, 0, 0)

            self.proxy = LineEdit(self._network_card["body"])
            self.proxy.setPlaceholderText("http://127.0.0.1:7890，留空表示不使用代理")
            self.concurrent = LineEdit(self._network_card["body"])
            self.concurrent.setPlaceholderText("3")
            self.fragments = LineEdit(self._network_card["body"])
            self.fragments.setPlaceholderText("4（建议 1–16）")
            self.rate_limit = LineEdit(self._network_card["body"])
            self.rate_limit.setPlaceholderText("如 5M 表示每秒 5 MB，留空不限速")

            net_form.addRow("代理服务器", self.proxy)
            net_form.addRow("同时下载任务数", self.concurrent)
            net_form.addRow("单任务分片并发数", self.fragments)
            net_form.addRow("下载速度限制", self.rate_limit)
            body_layout.addWidget(self._network_card["widget"])

            # ---- 4) 通用嗅探卡（折叠，默认收起——高级项） ----
            # 只有「未知站点」才会走这条路：registry 里 GenericAdapter 的
            # priority=-1，抖音 / B 站等具体平台永远先匹配，这些开关对它们无效。
            self._sniff_card = self._build_card(
                "通用嗅探（高级）",
                "遇到暂不支持的视频网站时，自动用无头浏览器找出真实的视频地址",
            )
            sniff_form = QFormLayout(self._sniff_card["body"])
            sniff_form.setVerticalSpacing(SPACE_MD)
            sniff_form.setHorizontalSpacing(SPACE_LG)
            sniff_form.setContentsMargins(0, 0, 0, 0)

            self.sniff_enabled = SwitchButton(self._sniff_card["body"])
            self.sniff_duration = LineEdit(self._sniff_card["body"])
            self.sniff_duration.setPlaceholderText("15（秒，建议 5–60）")
            self.sniff_headless = SwitchButton(self._sniff_card["body"])
            self.sniff_auto_play = SwitchButton(self._sniff_card["body"])
            self.sniff_user_agent = LineEdit(self._sniff_card["body"])
            self.sniff_user_agent.setPlaceholderText("留空用浏览器默认 UA")

            sniff_form.addRow("启用通用嗅探", self.sniff_enabled)
            sniff_form.addRow("嗅探时长（秒）", self.sniff_duration)
            sniff_form.addRow("无头模式", self.sniff_headless)
            sniff_form.addRow("自动播放触发", self.sniff_auto_play)
            sniff_form.addRow("User-Agent", self.sniff_user_agent)

            # 插件依赖提示：嗅探靠「通用嗅探插件」（Playwright + Chromium）
            # 才能跑，没装时开关开着也只会静默失败——必须在卡内说清楚，
            # 否则用户不知道要滚到「功能插件」卡去装。状态延迟一拍刷新
            # （probe 是纯读但构造期不想做任何 IO）。
            self._sniff_plugin_hint = QLabel("", self._sniff_card["body"])
            self._sniff_plugin_hint.setWordWrap(True)
            sniff_form.addRow("", self._sniff_plugin_hint)
            QTimer.singleShot(0, self._refresh_sniff_plugin_hint)

            # 把整个 body 收起来，默认折叠。0.3.4 起改为可折叠，
            # 让 99% 用不到嗅探的用户少看到一整张。
            self._sniff_card["body"].setVisible(False)
            # 标题加点击收折的小箭头：复用 header 右侧 + addStretch
            # 留位，再加一个 SwitchButton 风格的「显示高级」按钮。
            # 直接用 PushButton 的 checkable 模式最省事。
            from qfluentwidgets import PushButton as _PB
            self._sniff_toggle_btn = _PB("显示高级", self._sniff_card["widget"])
            self._sniff_toggle_btn.setCheckable(True)
            self._sniff_toggle_btn.setFixedWidth(96)
            self._sniff_toggle_btn.toggled.connect(self._on_sniff_toggle)
            self._sniff_card["title_row"].addWidget(self._sniff_toggle_btn)
            body_layout.addWidget(self._sniff_card["widget"])

            # ---- 5) 界面卡（主题 + 语言；下载行为偏好已迁入下载卡） ----
            self._appearance_card = self._build_card(
                "界面",
                "换个配色，或把界面换成你熟悉的语言",
            )
            appearance_form = QFormLayout(self._appearance_card["body"])
            appearance_form.setVerticalSpacing(SPACE_MD)
            appearance_form.setHorizontalSpacing(SPACE_LG)
            appearance_form.setContentsMargins(0, 0, 0, 0)

            self.theme = ComboBox(self._appearance_card["body"])
            self.theme.addItems(theme_labels())
            appearance_form.addRow("主题", self.theme)

            # 语言：切换后需重启生效（已渲染的控件不会自动重译），
            # 所以这里只写配置、不实时切——和 theme 的「实时预览」不同档。
            from ..i18n import (
                available_languages,
                current_language,
                language_labels,
                tr,
            )
            self.language = ComboBox(self._appearance_card["body"])
            self.language.addItems(language_labels())
            # 把当前生效语言反映到下拉框（不触发 set_language）。
            langs = available_languages()
            try:
                self.language.setCurrentIndex(langs.index(current_language()))
            except ValueError:
                pass
            appearance_form.addRow(tr("language.label"), self.language)

            # 关窗行为：点 X 是藏到托盘还是直接退出。默认藏——下载在跑
            # 时关窗应当是「放后台」而不是「打断任务」。
            self.close_to_tray = SwitchButton(self._appearance_card["body"])
            appearance_form.addRow("关闭窗口时最小化到托盘", self.close_to_tray)

            body_layout.addWidget(self._appearance_card["widget"])

            # ---- 6) Cookie 与存储卡（合并了「启用数据库」） ----
            # 0.3.4：把「启用数据库」开关收进本卡。
            # 数据库、cookie、配置都在 ~/.doubi/ 下，让用户在一张卡里
            # 完整看到「本地数据都藏在哪里」。
            self._cookie_card = self._build_card(
                "存储",
                "登录凭据和下载记录都保存在 ~/.doubi/ 目录下",
            )
            cookie_form = QFormLayout(self._cookie_card["body"])
            cookie_form.setVerticalSpacing(SPACE_MD)
            cookie_form.setHorizontalSpacing(SPACE_LG)
            cookie_form.setContentsMargins(0, 0, 0, 0)

            self.cookies_dir_label = LineEdit(self._cookie_card["body"])
            self.cookies_dir_label.setReadOnly(True)
            self.open_cookies_btn = PushButton("打开目录", self._cookie_card["body"])
            self.open_cookies_btn.setFixedWidth(96)
            self.open_cookies_btn.clicked.connect(self._on_open_cookies_dir)
            cookies_row = QHBoxLayout()
            cookies_row.setContentsMargins(0, 0, 0, 0)
            cookies_row.setSpacing(SPACE_SM)
            cookies_row.addWidget(self.cookies_dir_label, 1)
            cookies_row.addWidget(self.open_cookies_btn)
            cookies_holder = QWidget()
            cookies_holder.setStyleSheet("background: transparent;")
            cookies_holder.setLayout(cookies_row)
            cookie_form.addRow("登录凭据目录", cookies_holder)

            self.database = SwitchButton(self._cookie_card["body"])
            cookie_form.addRow("记录下载历史", self.database)
            body_layout.addWidget(self._cookie_card["widget"])

            # 0.3.9：快捷键速查卡也放进滚动区（之前在 ``outer`` 里、scroll
            # 之外的兄弟节点，导致它的自然高度永远要占满屏底）。
            # 卡片**默认折叠**——只露标题 + 「N 个快捷键 · 展开」按钮，
            # 不占额外高度。点开后才显示分组列表。
            self._shortcut_card = self._build_card(
                title="快捷键",
                subtitle="常用操作都有键盘快捷键，本列表随快捷键增减自动刷新。",
            )
            # 在 body 上挂一个独立 QVBoxLayout 放占位和重建后的分组列表。
            # _build_card 内部 body 是空 QWidget，没有自带 layout——加一层
            # 让我们 rebuild 时可以 takeAt(0) 清空而不动标题区。
            self._shortcut_body_layout = QVBoxLayout(self._shortcut_card["body"])
            self._shortcut_body_layout.setContentsMargins(0, 0, 0, 0)
            self._shortcut_body_layout.setSpacing(SPACE_SM)
            self._shortcut_placeholder = StrongBodyLabel(
                "尚未加载快捷键列表。", self._shortcut_card["body"],
            )
            self._shortcut_placeholder.setStyleSheet(muted_qss())
            self._shortcut_body_layout.addWidget(self._shortcut_placeholder)

            # 0.3.9：折叠状态 + 标题右侧的「展开/收起」按钮
            self._shortcut_collapsed = True
            self._shortcut_toggle_btn = PushButton("展开", self._shortcut_card["body"])
            self._shortcut_toggle_btn.setFixedWidth(80)
            self._shortcut_toggle_btn.clicked.connect(self._toggle_shortcut_card)
            self._shortcut_card["title_row"].addWidget(self._shortcut_toggle_btn)
            # 收起时整个 body 隐藏，节省卡片高度
            self._shortcut_card["body"].hide()
            self._shortcut_visible_count = 0   # 重建后更新（"N 个快捷键"）

            body_layout.addWidget(self._shortcut_card["widget"])

            # ---- 8) 功能插件卡 ----
            # 0.3.14 体积策略：安装包只带必需依赖，大型可选件（playwright
            # + Chromium，约 170 MB 下载）降级为插件，用户在这里一键安装。
            # 核心逻辑在 core.plugin_manager（纯 stdlib，可测试）。
            self._plugins_card = self._build_plugins_card()
            body_layout.addWidget(self._plugins_card["widget"])

            # ---- 8.5) 影视卡（MacCMS 聚合，BeyondTV 移植） ----
            # 开关走 AppConfig 自动保存链；内容源清单是数据不是偏好，
            # 启停/检测即时落盘 ~/.doubi/maccms_sources.json。
            self._media_card = self._build_media_card()
            body_layout.addWidget(self._media_card["widget"])

            # ---- 9) 底部双列区：关于与更新 + 诊断 ----
            # 这两张卡内容都是「一行状态 + 一个按钮」，独占全宽浪费横向
            # 空间、拉长页面。两列并排把底部收短一整屏的 1/4。
            # 注意各卡内部仍是自己的 QVBoxLayout，双列只是摆放位置。
            bottom_row = QHBoxLayout()
            bottom_row.setContentsMargins(0, 0, 0, 0)
            bottom_row.setSpacing(SPACE_LG)

            self._update_card = self._build_update_card()
            bottom_row.addWidget(self._update_card["widget"], 1)

            self._diagnostics_card = self._build_diagnostics_card()
            bottom_row.addWidget(self._diagnostics_card["widget"], 1)

            body_layout.addLayout(bottom_row)

            body_layout.addStretch(1)

            self._body_scroll.setWidget(body)
            outer.addWidget(self._body_scroll, 1)

        # ---------------------------------------------------------- shortcuts

        def set_shortcuts(self, manager) -> None:
            """主窗口注入 :class:`ShortcutManager` 引用。

            注入后立即 rebuild 快捷键速查卡片。如果调用前页面已经被用户
            看过，也仍要 rebuild —— 不能假设用户在主窗口注册前看过。
            """
            self._shortcuts_mgr = manager
            self._rebuild_shortcuts_card()

        def _rebuild_shortcuts_card(self) -> None:
            """把 self._shortcut_card 里的占位替换成分组卡片列表。

            数据来源：``self._shortcuts_mgr.cheat_sheet()`` 返回
            ``dict[category, list[ShortcutSpec]]``。每个 spec 显示
            ``key + name + description`` 三栏。
            """
            if not hasattr(self, "_shortcut_card"):
                # 还没 build_ui —— 等 build_ui 完成后 set_shortcuts 会被调
                # 一次，彼时再走 rebuild 路径
                return
            layout = self._shortcut_body_layout
            # 清掉旧 widget（占位 / 上一次 rebuild 留的）
            while layout.count():
                item = layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()

            mgr = self._shortcuts_mgr
            if mgr is None:
                placeholder = StrongBodyLabel(
                    "快捷键未注入；仅在主窗口中构造时会注入。",
                    self._shortcut_card["body"],
                )
                placeholder.setStyleSheet(muted_qss())
                layout.addWidget(placeholder)
                self._shortcut_visible_count = 0
                self._refresh_shortcut_toggle_btn()
                return

            cheat = mgr.cheat_sheet()
            total = 0
            for category in cheat:   # dict preserves insertion order
                total += len(cheat[category])
                # 一级标题：分类
                cat_label = StrongBodyLabel(
                    category, self._shortcut_card["body"],
                )
                cat_label.setStyleSheet(heading_qss(3))
                layout.addWidget(cat_label)
                # 二级表格：key + 名称 + 描述
                rows_layout = QVBoxLayout()
                rows_layout.setContentsMargins(0, 0, 0, 0)
                rows_layout.setSpacing(SPACE_XS)
                for spec in cheat[category]:
                    row = QHBoxLayout()
                    row.setContentsMargins(0, 0, 0, 0)
                    row.setSpacing(SPACE_MD)
                    key_label = QLabel(spec.key, self._shortcut_card["body"])
                    # 用 progress_normal token 色 + 粗体——和普通色块遥相
                    # 呼应（主题的「正在运行」色），让快捷键组合在视觉上
                    # 第一眼就能识别。progress_normal 而不是 accent：
                    # theme tokens dict 里没 "accent" 这个 key（UI_DESIGN
                    # §3 表格里有，但 tokens 字典只放了实际用到的键）。
                    key_label.setStyleSheet(
                        f"color: {token('progress_normal')}; font-weight: 600;"
                    )
                    key_label.setFixedWidth(110)
                    name_label = QLabel(spec.name, self._shortcut_card["body"])
                    name_label.setStyleSheet(body_qss())
                    name_label.setFixedWidth(140)
                    desc_label = QLabel(spec.description, self._shortcut_card["body"])
                    desc_label.setStyleSheet(muted_qss())
                    desc_label.setWordWrap(True)
                    row.addWidget(key_label, 0)
                    row.addWidget(name_label, 0)
                    row.addWidget(desc_label, 1)
                    rows_layout.addLayout(row)
                layout.addLayout(rows_layout)
                # 分类之间留一道细分隔线
                layout.addWidget(build_section_divider()(self._shortcut_card["body"]))

            # 0.3.9：把总条数同步给折叠按钮——折叠态显示「N 个快捷键 · 展开」，
            # 展开态显示「收起」。折叠时 body 仍按既定隐藏，否则它就白盖一层。
            self._shortcut_visible_count = total
            self._refresh_shortcut_toggle_btn()
            if self._shortcut_collapsed:
                self._shortcut_card["body"].hide()

        def _refresh_shortcut_toggle_btn(self) -> None:
            """根据 ``_shortcut_collapsed`` + ``_shortcut_visible_count`` 更新按钮文案。"""
            btn = self._shortcut_toggle_btn
            n = self._shortcut_visible_count
            if self._shortcut_collapsed:
                if n <= 0:
                    btn.setText("展开")
                else:
                    btn.setText(f"{n} 个快捷键 · 展开")
            else:
                btn.setText("收起")

        def _toggle_shortcut_card(self) -> None:
            """切换快捷键速查卡的展开/折叠。"""
            self._shortcut_collapsed = not self._shortcut_collapsed
            if self._shortcut_collapsed:
                self._shortcut_card["body"].hide()
            else:
                self._shortcut_card["body"].show()
            self._refresh_shortcut_toggle_btn()

        # ---------------------------------------------------- 下载卡辅助

        def _refresh_sniff_plugin_hint(self) -> None:
            """嗅探卡内的插件依赖提示，随插件安装状态变化。

            未装 → 提示去「功能插件」卡安装；已装 → 提示消失（不占高度）。
            插件卡在嗅探卡之后构建，装完插件刷新插件卡状态时顺带刷这里。
            """
            from ...core.plugin_manager import probe_sniffer_plugin

            try:
                status = probe_sniffer_plugin()
            except Exception:  # noqa: BLE001 — 探针按约定不抛
                status = None
            if status is None or status.ready:
                self._sniff_plugin_hint.clear()
                self._sniff_plugin_hint.hide()
                return
            self._sniff_plugin_hint.setText(
                "提示：通用嗅探需要先安装「功能插件」卡中的通用嗅探插件"
                "（约 170 MB），否则嗅探不会生效。"
            )
            self._sniff_plugin_hint.show()

        def _on_browse_output_root(self) -> None:
            """「浏览…」：选目录回填保存位置输入框。

            旧值作为对话框起始目录（不存在时退用户主目录）；取消不改动。
            回填即触发 textChanged → 自动保存链路，与手输完全等价。
            """
            from PySide6.QtWidgets import QFileDialog

            current = self.output_root.text().strip()
            start_dir = current if current and Path(current).exists() else str(Path.home())
            picked = QFileDialog.getExistingDirectory(
                self, "选择视频保存位置", start_dir,
            )
            if not picked:
                return  # 用户取消
            self.output_root.setText(picked)

        #: 文件命名规则可用的变量（与 core/naming.py 的支持列表一一对应；
        #: {ext} 由引擎追加，不暴露给用户）。
        _NAMING_TOKENS = (
            ("{title}", "视频标题"),
            ("{author}", "作者昵称"),
            ("{date}", "发布日期（年-月-日）"),
            ("{platform}", "来源平台"),
            ("{item_id}", "视频 ID"),
            ("{index}", "合集内序号（001 起）"),
            ("{quality}", "清晰度"),
        )
        _NAMING_EXAMPLE = "{date}_{author} - {title}"

        def _on_naming_detail_toggle(self, on: bool) -> None:
            """展开 / 收起「可用变量」说明，并给出一个可直接采用的示例。"""
            self._naming_detail.setVisible(on)
            if not on:
                self._naming_detail_toggle.setText("可用变量")
                return
            tokens_html = "<br>".join(
                f"<b>{token}</b> — {meaning}"
                for token, meaning in self._NAMING_TOKENS
            )
            self._naming_detail.setTextFormat(Qt.RichText)
            self._naming_detail.setText(
                f"{tokens_html}<br><br>"
                f"示例：<b>{self._NAMING_EXAMPLE}</b> 会保存为"
                f"「2026-11-27 张三 - 旅拍混剪.mp4」这样的文件名。"
            )
            self._naming_detail.setStyleSheet(muted_qss())
            self._naming_detail_toggle.setText("收起变量")

        def _on_sniff_toggle(self, on: bool) -> None:
            """嗅探卡折叠/展开。0.3.4 默认折叠，少一张卡挤在主页面里。"""
            self._sniff_card["body"].setVisible(on)
            self._sniff_toggle_btn.setText("隐藏高级" if on else "显示高级")

        # -------------------------------------------------------- 诊断卡

        # -------------------------------------------------------- 更新卡

        # -------------------------------------------------------- 插件卡

        def _build_plugins_card(self) -> dict:
            """「功能插件」卡：通用嗅探（playwright + Chromium）按需安装。

            0.3.14 体积策略的 GUI 面：安装包不再捆绑 playwright 与
            Chromium 内核（合计约 500 MB 磁盘），通用嗅探与抖音浏览器
            登录降级为可选插件。本卡提供：

            * 状态探针（probe_sniffer_plugin，纯读不联网）
            * 一键安装（工作线程跑 install_sniffer_plugin，进度条 +
              阶段文案 + 最近一行日志实时刷新）
            * 安装完成自动重探 + toast 收尾

            反馈设计：进度条显示总体百分比（library 0-20% / browser
            20-100%，从 playwright 下载输出解析），下面一行显示当前
            阶段，再下面一行滚动最近日志——三层反馈对应「整体到哪了 /
            现在在干什么 / 刚发生了什么」。
            """
            card_dict = self._build_card(
                title="功能插件",
                subtitle="大型可选功能不默认内置，需要时一键安装",
            )
            body = card_dict["body"]
            from qfluentwidgets import BodyLabel, ProgressBar

            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(SPACE_SM)

            # 状态行
            self._plugin_status_label = BodyLabel("", body)
            self._plugin_status_label.setWordWrap(True)
            body_layout.addWidget(self._plugin_status_label)
            self._refresh_plugin_status()

            # 进度条 + 阶段行（安装时才可见）
            self._plugin_progress = ProgressBar(body)
            self._plugin_progress.setFixedWidth(320)
            self._plugin_progress.setValue(0)
            self._plugin_progress.hide()
            body_layout.addWidget(self._plugin_progress)

            self._plugin_stage_label = BodyLabel("", body)
            self._plugin_stage_label.setStyleSheet(muted_qss())
            self._plugin_stage_label.setWordWrap(True)
            self._plugin_stage_label.hide()
            body_layout.addWidget(self._plugin_stage_label)

            # 日志行（最近一条；完整日志走诊断包）
            self._plugin_log_label = BodyLabel("", body)
            self._plugin_log_label.setStyleSheet(muted_qss())
            self._plugin_log_label.setWordWrap(True)
            self._plugin_log_label.hide()
            body_layout.addWidget(self._plugin_log_label)

            # 按钮行
            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, 0, 0, 0)
            btn_row.setSpacing(SPACE_SM)
            self._plugin_install_btn = PushButton("安装插件", body)
            self._plugin_install_btn.setFixedWidth(110)
            self._plugin_install_btn.clicked.connect(self._on_install_sniffer)
            btn_row.addWidget(self._plugin_install_btn)
            btn_row.addStretch(1)
            body_layout.addLayout(btn_row)

            return {"widget": card_dict["widget"], "body": body}

        def _refresh_plugin_status(self) -> None:
            """重探插件状态并刷新状态行 + 按钮可用性。纯读，毫秒级。"""
            from ...core.plugin_manager import probe_sniffer_plugin

            try:
                status = probe_sniffer_plugin()
            except Exception:  # noqa: BLE001 — 探针按约定不抛，防御一层
                status = None
            if status is None:
                self._plugin_status_label.setText("插件状态未知。")
                return
            self._plugin_status_label.setText(f"通用嗅探（Playwright + Chromium）：{status.summary()}")
            if hasattr(self, "_plugin_install_btn"):
                # 已就绪时禁用安装按钮——重复安装没有意义
                self._plugin_install_btn.setEnabled(not status.ready)
                self._plugin_install_btn.setText(
                    "重新安装" if status.ready else "安装插件"
                )

        def _on_install_sniffer(self) -> None:
            """「安装插件」按钮：工作线程安装，三层反馈实时刷新。

            回调从工作线程进来，必须 marshal 回主线程才能碰 Qt 控件
            ——与更新卡同款 ``QTimer.singleShot(0, receiver, fn)`` 路径。
            安装期间禁用按钮防重复点击；结束后自动重探状态。
            """
            from PySide6.QtCore import QRunnable, QThreadPool, QTimer
            from PySide6.QtCore import Slot as _Slot

            btn = self._plugin_install_btn
            btn.setEnabled(False)
            btn.setText("安装中…")
            self._plugin_progress.setValue(0)
            self._plugin_progress.show()
            self._plugin_stage_label.show()
            self._plugin_log_label.show()
            page_holder = {"page": self}
            timer_holder = {"timer": QTimer(self)}
            timer_holder["timer"].setSingleShot(False)
            timer_holder["timer"].setInterval(50)
            # 进度事件队列：工作线程只往里塞，主线程定时器统一消费——
            # 比每条事件一个 singleShot 更省（下载输出可达每秒几十行）。
            pending_events: list = []

            class _InstallRunnable(QRunnable):
                @_Slot()
                def run(self) -> None:
                    from ...core import plugin_manager

                    def cb(event) -> None:
                        pending_events.append(event)

                    result = None
                    try:
                        result = plugin_manager.install_sniffer_plugin(cb)
                    except Exception:  # noqa: BLE001 — 安装绝不崩 GUI
                        from ...core.plugin_manager import PluginInstallResult

                        result = PluginInstallResult(
                            ok=False, message="安装过程出现未预期错误。"
                        )
                    pending_events.append(result)

            from ...core.plugin_manager import PluginInstallResult

            def _drain() -> None:
                """主线程消费队列：刷 UI；拿到最终 result 就收尾。"""
                final = None
                while pending_events:
                    event = pending_events.pop(0)
                    if isinstance(event, PluginInstallResult):
                        final = event
                        continue
                    kind = getattr(event, "kind", "")
                    if kind == "percent" and event.percent is not None:
                        self._plugin_progress.setValue(event.percent)
                    elif kind == "stage":
                        self._plugin_stage_label.setText(event.stage_detail)
                        self._plugin_log_label.setText("")
                    elif kind == "line" and event.message.strip():
                        self._plugin_log_label.setText(
                            f"… {event.message[-120:]}"
                        )
                    elif kind == "error":
                        self._plugin_stage_label.setText(event.message)
                if final is not None:
                    timer_holder["timer"].stop()
                    self._plugin_install_btn.setEnabled(True)
                    self._plugin_install_btn.setText("安装插件")
                    self._plugin_progress.hide()
                    self._plugin_stage_label.hide()
                    self._plugin_log_label.hide()
                    self._refresh_plugin_status()
                    # 插件装完/重装后嗅探卡的依赖提示要跟着消失
                    self._refresh_sniff_plugin_hint()
                    from ..feedback import toast_error, toast_success

                    if final.ok:
                        toast_success(self, "插件安装完成", final.message)
                    else:
                        toast_error(self, "插件安装失败", final.message[:200])

            timer_holder["timer"].timeout.connect(_drain)
            timer_holder["timer"].start()
            QThreadPool.globalInstance().start(_InstallRunnable())

        def _build_media_card(self) -> dict:
            """「影视」卡：功能开关 + 内容源管理（启停 / 检测 / 添加）。

            源清单由 :class:`doubi.maccms.sources.SourceStore` 持有——
            本卡只做 UI 映射，启停 / 添加 / 检测都即时写盘，不走
            config.yml 保存链（那是给 AppConfig 字段用的）。
            """
            from ...maccms.sources import default_store

            self._media_store = default_store()
            card_dict = self._build_card(
                "影视",
                "MacCMS 影视聚合（热门影视 + 搜索下载）；源启停与检测即时保存",
            )
            body = card_dict["body"]
            form = QFormLayout(body)
            form.setVerticalSpacing(SPACE_MD)
            form.setHorizontalSpacing(SPACE_LG)
            form.setContentsMargins(0, 0, 0, 0)

            self.maccms_enabled = SwitchButton(body)
            form.addRow("启用影视页（重启后生效）", self.maccms_enabled)
            self.maccms_douban_enabled = SwitchButton(body)
            form.addRow("热门影视卡片墙（豆瓣发现）", self.maccms_douban_enabled)

            # ---- 源列表 ----
            self._media_table = TableWidget(body)
            self._media_table.setColumnCount(4)
            self._media_table.setHorizontalHeaderLabels(["名称", "地址", "状态", "启用"])
            self._media_table.verticalHeader().hide()
            self._media_table.setWordWrap(False)
            self._media_table.setEditTriggers(TableWidget.NoEditTriggers)
            self._media_table.setSelectionBehavior(TableWidget.SelectRows)
            self._media_table.verticalHeader().setDefaultSectionSize(30)
            self._media_table.setMinimumHeight(220)
            form.addRow("内容源（点击「启用」列勾选 / 取消）", self._media_table)

            # ---- 源操作按钮行 ----
            src_btn_row = QHBoxLayout()
            src_btn_row.setContentsMargins(0, 0, 0, 0)
            src_btn_row.setSpacing(SPACE_SM)
            self._media_enable_all_btn = PushButton("全部启用", body)
            self._media_enable_all_btn.clicked.connect(
                lambda: self._on_media_set_all(True)
            )
            self._media_disable_all_btn = PushButton("全部停用", body)
            self._media_disable_all_btn.clicked.connect(
                lambda: self._on_media_set_all(False)
            )
            self._media_test_btn = PushButton("检测选中源", body)
            self._media_test_btn.clicked.connect(self._on_media_test_selected)
            src_btn_row.addWidget(self._media_enable_all_btn)
            src_btn_row.addWidget(self._media_disable_all_btn)
            src_btn_row.addWidget(self._media_test_btn)
            src_btn_row.addStretch(1)
            src_btn_holder = QWidget(body)
            src_btn_holder.setStyleSheet("background: transparent;")
            src_btn_holder.setLayout(src_btn_row)
            form.addRow("", src_btn_holder)

            # ---- 添加自定义源 ----
            self._media_new_name = LineEdit(body)
            self._media_new_name.setPlaceholderText("源名称，如 我的源")
            self._media_new_url = LineEdit(body)
            self._media_new_url.setPlaceholderText(
                "接口地址，如 https://example.com/api.php/provide/vod/"
            )
            self._media_new_mode = ComboBox(body)
            self._media_new_mode.addItems(["json", "html"])
            self._media_add_btn = PushButton("添加", body)
            self._media_add_btn.setFixedWidth(72)
            self._media_add_btn.clicked.connect(self._on_media_add_source)
            add_row = QHBoxLayout()
            add_row.setContentsMargins(0, 0, 0, 0)
            add_row.setSpacing(SPACE_SM)
            add_row.addWidget(self._media_new_name, 1)
            add_row.addWidget(self._media_new_url, 2)
            add_row.addWidget(self._media_new_mode, 0)
            add_row.addWidget(self._media_add_btn, 0)
            add_holder = QWidget(body)
            add_holder.setStyleSheet("background: transparent;")
            add_holder.setLayout(add_row)
            form.addRow("添加自定义源", add_holder)

            self._refresh_media_table()
            self._media_table.cellClicked.connect(self._on_media_cell_clicked)
            return card_dict

        # ---------------------------------------------------- 影视源辅助

        def _refresh_media_table(self) -> None:
            """源清单 → 表格。启用列用 checkbox 单元格，点击即切换。"""
            from PySide6.QtCore import Qt as _Qt
            from PySide6.QtWidgets import QTableWidgetItem as _QTableWidgetItem

            sources = self._media_store.all_sources()
            self._media_table.setRowCount(len(sources))
            for i, src in enumerate(sources):
                name_item = _QTableWidgetItem(src.name)
                name_item.setData(_Qt.UserRole, src.id)
                self._media_table.setItem(i, 0, name_item)
                self._media_table.setItem(i, 1, _QTableWidgetItem(src.url))
                self._media_table.setItem(i, 2, _QTableWidgetItem(src.status))
                enable_item = _QTableWidgetItem()
                enable_item.setFlags(
                    _Qt.ItemIsEnabled | _Qt.ItemIsUserCheckable
                )
                enable_item.setCheckState(
                    _Qt.Checked if src.enabled else _Qt.Unchecked
                )
                self._media_table.setItem(i, 3, enable_item)
            self._media_table.setColumnWidth(0, 130)
            self._media_table.setColumnWidth(2, 170)

        def _on_media_cell_clicked(self, row: int, column: int) -> None:
            """「启用」列被点击 → 翻转启停并写盘。"""
            from PySide6.QtCore import Qt as _Qt

            if column != 3 or row < 0:
                return
            item = self._media_table.item(row, 0)
            if item is None:
                return
            sid = item.data(_Qt.UserRole)
            src = self._media_store.get(sid)
            if src is None:
                return
            self._media_store.set_enabled(sid, not src.enabled)
            check_item = self._media_table.item(row, 3)
            if check_item is not None:
                check_item.setCheckState(
                    _Qt.Checked if not src.enabled else _Qt.Unchecked
                )

        def _on_media_set_all(self, enabled: bool) -> None:
            self._media_store.set_all_enabled(enabled)
            self._refresh_media_table()
            toast_success(
                self, "已更新源启用状态",
                f"全部{'启用' if enabled else '停用'}，共 "
                f"{len(self._media_store.all_sources())} 个源。",
            )

        def _on_media_add_source(self) -> None:
            from ...maccms.sources import MaccmsSource, allowed_url, source_id

            name = self._media_new_name.text().strip()[:40]
            url = self._media_new_url.text().strip()
            if not name or not allowed_url(url):
                toast_warning(self, "无法添加", "请填写源名称和有效的 http(s) 接口地址。")
                return
            mode = self._media_new_mode.currentText() or "json"
            sid = source_id(url)
            self._media_store.upsert(MaccmsSource(
                id=sid, url=url, name=name,
                detail_mode="html" if mode == "html" else "json",
                enabled=True, builtin=False, status="未检测",
            ))
            self._media_new_name.clear()
            self._media_new_url.clear()
            self._refresh_media_table()
            toast_success(self, "源已添加", f"{name}（{mode} 详情）")

        def _on_media_test_selected(self) -> None:
            """检测选中源（后台线程跑，完成后回主线程刷新状态列）。"""
            from PySide6.QtCore import QTimer as _QTimer

            rows = sorted({idx.row() for idx in self._media_table.selectedIndexes()})
            if not rows:
                toast_warning(self, "没有选中源", "先选中要检测的行（可按住 Ctrl 多选）。")
                return
            sids = []
            for r in rows:
                item = self._media_table.item(r, 0)
                if item is not None:
                    sids.append(item.data(Qt.UserRole))
            sources = [s for s in (self._media_store.get(sid) for sid in sids) if s]
            if not sources:
                return
            self._media_test_btn.setEnabled(False)

            def _run_in_thread() -> None:
                import asyncio

                results: dict[str, str] = {}
                for src in sources:
                    try:
                        from ...maccms.client import search_source

                        movies = asyncio.run(search_source(src, "test", timeout=10.0))
                        results[src.id] = f"连接成功 · {len(movies)} 项"
                        self._media_store.record_success(src.name)
                    except Exception as exc:  # noqa: BLE001 — 单源失败隔离
                        from ...maccms.client import friendly_error

                        results[src.id] = f"连接失败 · {friendly_error(str(exc))}"
                    src.status = results[src.id]
                self._media_store.persist()
                _QTimer.singleShot(0, self, lambda: self._on_media_test_done(results))

            import threading

            threading.Thread(target=_run_in_thread, daemon=True).start()

        def _on_media_test_done(self, results: dict[str, str]) -> None:
            """检测完成（主线程）：刷新状态列 + 解锁按钮。"""
            from PySide6.QtWidgets import QTableWidgetItem as _QTableWidgetItem

            for i in range(self._media_table.rowCount()):
                item = self._media_table.item(i, 0)
                if item is None:
                    continue
                status = results.get(item.data(Qt.UserRole))
                if status is not None:
                    self._media_table.setItem(i, 2, _QTableWidgetItem(status))
            self._media_test_btn.setEnabled(True)
            toast_success(self, "检测完成", f"{len(results)} 个源已检测。")

        def _build_update_card(self) -> dict:
            """「关于与更新」卡：版本信息 + 手动检查 + 启动检查开关。

            查询走 :mod:`doubi.core.update_check`（stdlib urllib，8s 超时，
            多镜像回退，失败静默返回 None）。结果展示在卡内的状态行，
            有新版时把 Release 链接复制进剪贴板（不在 GUI 里开浏览器
            是刻意的——保持与其他卡片「只展示不跳转」的一致性）。
            """
            import doubi

            card_dict = self._build_card(
                title="关于",
                subtitle=f"DouBi v{doubi.__version__} — 多平台视频下载助手",
            )
            body = card_dict["body"]
            from qfluentwidgets import BodyLabel

            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(SPACE_SM)

            self._update_status = BodyLabel(
                f"当前版本 v{doubi.__version__}。点「检查更新」查询 GitHub Releases。",
                body,
            )
            self._update_status.setStyleSheet(muted_qss())
            self._update_status.setWordWrap(True)
            body_layout.addWidget(self._update_status)

            # CLI 同配置提示：GUI 写的 config.yml 就是 CLI / REST 读的
            # 同一份文件——这条跨端能力此前在 GUI 里完全不可见。
            cli_hint = BodyLabel(
                "这里保存的设置同样对命令行（doubi CLI）生效。",
                body,
            )
            cli_hint.setStyleSheet(muted_qss())
            cli_hint.setWordWrap(True)
            body_layout.addWidget(cli_hint)

            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, 0, 0, 0)
            btn_row.setSpacing(SPACE_SM)

            self._check_update_btn = PushButton("检查更新", body)
            self._check_update_btn.setFixedWidth(110)
            self._check_update_btn.clicked.connect(self._on_check_update)
            btn_row.addWidget(self._check_update_btn)

            # 开关与启动检查共用一份配置：勾选变化走既有自动保存链路
            # （checkedChanged → _schedule_auto_save → _write_config）。
            self.update_check_on_startup = SwitchButton(body)
            self.update_check_on_startup.setChecked(
                bool(getattr(self._cfg, "update_check_on_startup", True))
            )
            self.update_check_on_startup.checkedChanged.connect(
                self._schedule_auto_save
            )
            btn_row.addWidget(self.update_check_on_startup)
            launch_label = BodyLabel("启动时自动检查", body)
            launch_label.setStyleSheet(muted_qss())
            btn_row.addWidget(launch_label)
            btn_row.addStretch(1)

            body_layout.addLayout(btn_row)
            return {"widget": card_dict["widget"], "body": body}

        def _on_check_update(self) -> None:
            """「检查更新」按钮：后台线程查询 → 主线程更新状态行。

            查询在 ``QThreadPool`` 的工作线程里跑（最多 8s + 镜像重试），
            不卡 UI 线程；结果经 ``QMetaObject.invokeMethod`` 回主线程。
            失败/无结果时状态行直接说明，不弹 toast——手动检查是显式
            动作，行内反馈已足够。
            """
            from PySide6.QtCore import QRunnable, QThreadPool
            from PySide6.QtCore import Slot as _Slot

            btn = self._check_update_btn
            btn.setEnabled(False)
            btn.setText("检查中…")
            self._update_status.setText("正在查询 GitHub Releases…")
            self._update_status.setStyleSheet(muted_qss())

            class _CheckRunnable(QRunnable):
                @_Slot()
                def run(self) -> None:
                    from ...core import update_check

                    info = None
                    try:
                        info = update_check.fetch_latest_release()
                    except Exception:  # noqa: BLE001 — 查询绝不崩 GUI
                        info = None
                    # 回主线程：QTimer.singleShot(0, receiver, fn) 从工作
                    # 线程调用时会调度到 receiver 所属线程（主线程）的
                    # 事件循环，是 Qt 官方认可的跨线程 UI 更新路径。
                    from PySide6.QtCore import QTimer

                    page_ref = page_holder["page"]

                    def _deliver() -> None:
                        page_ref._check_update_btn.setEnabled(True)
                        page_ref._check_update_btn.setText("检查更新")
                        page_ref._show_update_result(info)

                    QTimer.singleShot(0, btn, _deliver)

            page_holder = {"page": self}
            QThreadPool.globalInstance().start(_CheckRunnable())

        def _show_update_result(self, info) -> None:
            """把 update_check 的结果渲染到状态行。``None`` 表示查询失败。"""

            if info is None:
                self._update_status.setText(
                    "查询失败（离线或被限流）。可稍后重试，或直接到\n"
                    "github.com/buxiaju/DouBi/releases 查看最新版本。"
                )
                self._update_status.setStyleSheet(muted_qss())
                return
            if info.update_available:
                self._update_status.setText(
                    f"✦ 发现新版本 v{info.latest_version}（当前 v{info.current_version}）。\n"
                    f"Release 页：{info.release_url}"
                )
                # 用强调色提示——主题 token 的 progress_normal 与快捷键
                # 键位色一致，视觉上「值得注意」但不刺眼。
                self._update_status.setStyleSheet(
                    f"color: {token('progress_normal')}; font-weight: 600;"
                )
                # 有新版时顺手复制 Release 链接，用户直接去浏览器粘贴。
                try:
                    from PySide6.QtWidgets import QApplication

                    QApplication.clipboard().setText(info.release_url)
                except Exception:  # noqa: BLE001
                    pass
            else:
                self._update_status.setText(
                    f"已是最新版本（v{info.current_version}）。"
                )
                self._update_status.setStyleSheet(muted_qss())

        def _build_diagnostics_card(self) -> dict:
            """诊断卡：导出诊断包。

            核心逻辑在 :func:`core.diagnostics.build_diagnostic_bundle`，
            本卡只负责：
                1. 弹 QFileDialog 选保存位置（默认 ``~/Downloads/doubi-diag-<时间>.zip``）
                2. 调 build_diagnostic_bundle
                3. toast 成功 / 失败
            """
            # _build_card 返回 dict（"widget" / "body" / "title" / "subtitle" / "title_row"），
            # 不是 3-tuple——别 unpack。
            card_dict = self._build_card(
                title="诊断",
                subtitle="遇到问题？导出日志和配置（自动脱敏）发给开发者即可定位",
            )
            body = card_dict["body"]
            from qfluentwidgets import BodyLabel

            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(SPACE_SM)

            hint = BodyLabel(
                "导出内容包括：配置文件、登录凭据文件和最近 5 个日志（敏感信息自动脱敏）。\n"
                "下载记录数据库不会包含在内。",
                body,
            )
            hint.setStyleSheet(muted_qss())
            hint.setWordWrap(True)
            body_layout.addWidget(hint)

            self._export_btn = PushButton("导出诊断包…", body)
            self._export_btn.clicked.connect(self._on_export_diagnostics)
            body_layout.addWidget(self._export_btn, 0, Qt.AlignLeft)

            return {"widget": card_dict["widget"], "body": body, "btn": self._export_btn}

        def _on_export_diagnostics(self) -> None:
            """「导出诊断包」按钮 click handler。

            弹 QFileDialog → 调 :func:`build_diagnostic_bundle` → toast 反馈。
            失败（含 OSError / PermissionError）只 toast，**不**抛。
            """
            from datetime import datetime

            from PySide6.QtWidgets import QFileDialog

            default_name = (
                f"doubi-diag-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
            )
            out_path, _selected = QFileDialog.getSaveFileName(
                self,
                "导出诊断包",
                default_name,
                "Zip (*.zip)",
            )
            if not out_path:
                return  # 用户取消
            try:
                result = build_diagnostic_bundle(Path(out_path))
            except (OSError, PermissionError, ValueError) as exc:
                logger.warning("diagnostics: export failed: %s", exc)
                toast_error(self, "诊断包导出失败", str(exc))
                return
            except Exception as exc:  # noqa: BLE001  # 兜底：诊断不应让 GUI 崩
                logger.exception("diagnostics: unexpected error: %s", exc)
                toast_error(self, "诊断包导出失败", str(exc))
                return
            toast_success(self, "诊断包已导出", result.name)

        def _build_card(self, title: str, subtitle: str) -> dict:
            """构造一张带「标题 / 副标题 / 右侧动作槽 / body 容器」的可复用卡片。

            返回值：
                ``{"widget": QWidget, "body": QWidget, "title_row": QHBoxLayout, ...}``

            ``title_row`` 是标题 + 副标题 + 右侧 action 槽的横向布局；
            调用方可以 ``title_row.addWidget(...)`` 把按钮挂到标题右侧，
            例如嗅探卡的「显示高级」折叠按钮。
            """
            SectionDivider = build_section_divider()
            from qfluentwidgets import CardWidget

            card = CardWidget(self)
            card.setObjectName("settingsCard")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(SPACE_LG, SPACE_MD, SPACE_LG, SPACE_LG)
            layout.setSpacing(SPACE_SM)

            # 标题 + 副标题 + 右侧动作槽
            title_row = QHBoxLayout()
            title_row.setContentsMargins(0, 0, 0, 0)
            title_row.setSpacing(SPACE_SM)
            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(2)
            title_label = StrongBodyLabel(card)
            title_label.setText(title)
            title_label.setStyleSheet(heading_qss(3))
            sub_label = QLabel(subtitle, card)
            sub_label.setStyleSheet(muted_qss())
            sub_label.setWordWrap(True)
            text_col.addWidget(title_label)
            text_col.addWidget(sub_label)
            title_row.addLayout(text_col, 1)
            layout.addLayout(title_row)

            # 分隔线
            divider = SectionDivider(card)
            layout.addWidget(divider)

            # body 容器
            body = QWidget(card)
            body.setStyleSheet("background: transparent;")
            layout.addWidget(body)

            return {
                "widget": card,
                "body": body,
                "title": title_label,
                "subtitle": sub_label,
                "title_row": title_row,
            }

        def _build_account_card(self) -> CardWidget:
            from ..i18n import tr
            card = CardWidget(self)
            card.setObjectName("settingsCard")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(SPACE_LG, SPACE_MD, SPACE_LG, SPACE_LG)
            layout.setSpacing(SPACE_MD)

            # 标题 + 副标题
            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(2)
            header_title = StrongBodyLabel(card)
            header_title.setText("账号与登录")
            header_title.setStyleSheet(heading_qss(3))
            text_col.addWidget(header_title)
            sub = QLabel("管理 B 站 / 抖音的登录态", card)
            sub.setStyleSheet(muted_qss())
            text_col.addWidget(sub)
            header.addLayout(text_col, 1)
            self.refresh_status_btn = PushButton("刷新状态", card)
            self.refresh_status_btn.clicked.connect(
                lambda: _spawn_account_refresh(self)
            )
            header.addWidget(self.refresh_status_btn)
            layout.addLayout(header)

            # 分隔线
            SectionDivider = build_section_divider()
            layout.addWidget(SectionDivider(card))

            # ---- B 站 row -----------------------------------------
            # PlatformBadge 是设计系统组件（UI_DESIGN §6.4），账号卡是
            # 它的声明使用场景——补上，与登录对话框的视觉一致。
            from ..widgets import build_platform_badge
            PlatformBadge = build_platform_badge()

            bili_row = QHBoxLayout()
            bili_row.setSpacing(SPACE_SM)
            self._bili_badge = PlatformBadge("B 站", card)
            bili_row.addWidget(self._bili_badge, 0)
            self.bili_status_label = StrongBodyLabel(card)
            self.bili_status_label.setText("B 站：正在检测…")
            bili_row.addWidget(self.bili_status_label, 1)
            self.bili_qr_btn = PushButton("登录", card)
            self.bili_qr_btn.clicked.connect(self._on_bilibili_qr_login)
            self.bili_import_btn = PushButton("导入 Cookie 文件", card)
            self.bili_import_btn.clicked.connect(self._on_bilibili_import)
            self.bili_logout_btn = PushButton("登出", card)
            self.bili_logout_btn.clicked.connect(self._on_bilibili_logout)
            bili_row.addWidget(self.bili_qr_btn)
            bili_row.addWidget(self.bili_import_btn)
            bili_row.addWidget(self.bili_logout_btn)
            layout.addLayout(bili_row)

            bili_detail = QLabel(
                tr("login.bili.settings_detail"),
                card,
            )
            bili_detail.setStyleSheet(muted_qss())
            bili_detail.setWordWrap(True)
            self._bili_detail = bili_detail
            layout.addWidget(bili_detail)

            # ---- 抖音 row -----------------------------------------
            dy_row = QHBoxLayout()
            dy_row.setSpacing(SPACE_SM)
            self._dy_badge = PlatformBadge("抖音", card)
            dy_row.addWidget(self._dy_badge, 0)
            self.dy_status_label = StrongBodyLabel(card)
            self.dy_status_label.setText("抖音：正在检测…")
            dy_row.addWidget(self.dy_status_label, 1)
            self.dy_qr_btn = PushButton("扫码登录", card)
            self.dy_qr_btn.clicked.connect(self._on_douyin_browser_login)
            self.dy_import_btn = PushButton("导入 Cookie 文件", card)
            self.dy_import_btn.clicked.connect(self._on_douyin_import)
            self.dy_logout_btn = PushButton("登出", card)
            self.dy_logout_btn.clicked.connect(self._on_douyin_logout)
            dy_row.addWidget(self.dy_qr_btn)
            dy_row.addWidget(self.dy_import_btn)
            dy_row.addWidget(self.dy_logout_btn)
            layout.addLayout(dy_row)

            dy_detail = QLabel(
                tr("login.dy.settings_detail"),
                card,
            )
            dy_detail.setStyleSheet(muted_qss())
            dy_detail.setWordWrap(True)
            self._dy_detail = dy_detail
            layout.addWidget(dy_detail)

            return card

        def _load_from_cfg(self):
            self.output_root.setText(str(self._cfg.output_root))
            self.filename_template.setText(self._cfg.filename_template)
            self._set_combo(self.container, self._cfg.container)
            self._set_combo(self.max_quality, self._cfg.max_quality)
            self.proxy.setText(self._cfg.proxy or "")
            self.concurrent.setText(str(self._cfg.concurrent_jobs))
            self.fragments.setText(
                str(getattr(self._cfg, "concurrent_fragments", 4))
            )
            self.rate_limit.setText(self._cfg.rate_limit or "")
            self.database.setChecked(self._cfg.database)
            self.write_nfo.setChecked(self._cfg.write_nfo)
            self.write_danmaku.setChecked(self._cfg.write_danmaku)
            self.write_subtitles.setChecked(self._cfg.write_subtitles)
            self.prompt_before_download.setChecked(self._cfg.prompt_before_download)
            self.clipboard_watch.setChecked(self._cfg.clipboard_watch)
            if hasattr(self, "close_to_tray"):
                self.close_to_tray.setChecked(
                    bool(getattr(self._cfg, "close_to_tray", True))
                )
            self._notify_combo_set(self._cfg.notify_on_completion)
            self.sniff_enabled.setChecked(self._cfg.sniff_enabled)
            self.sniff_duration.setText(str(self._cfg.sniff_duration_sec))
            self.sniff_headless.setChecked(self._cfg.sniff_headless)
            self.sniff_auto_play.setChecked(self._cfg.sniff_auto_play)
            self.sniff_user_agent.setText(self._cfg.sniff_user_agent or "")
            if hasattr(self, "update_check_on_startup"):
                self.update_check_on_startup.setChecked(
                    bool(getattr(self._cfg, "update_check_on_startup", True))
                )
            # 影视卡开关（构造顺序保证 _build_media_card 已建好）。
            if hasattr(self, "maccms_enabled"):
                self.maccms_enabled.setChecked(
                    bool(getattr(self._cfg, "maccms_enabled", True))
                )
            if hasattr(self, "maccms_douban_enabled"):
                self.maccms_douban_enabled.setChecked(
                    bool(getattr(self._cfg, "maccms_douban_enabled", True))
                )
            self._sync_theme_combo()
            self.cookies_dir_label.setText(
                str(Path.home() / ".doubi" / "cookies")
            )

        # ---------------------------------------------------- 主题

        def _sync_theme_combo(self) -> None:
            """把当前生效的主题反映到下拉框（不触发 set_theme）。"""
            name = resolve_theme(current_theme_name())
            names = theme_names()
            if name not in names:
                return
            idx = names.index(name)
            if self.theme.currentIndex() == idx:
                return
            self._syncing_theme = True
            try:
                self.theme.setCurrentIndex(idx)
            finally:
                self._syncing_theme = False
            # 同步刷新账号卡片的次级说明色，主题包里 text_muted 变了它也得变。
            self._refresh_muted_labels()

        def _refresh_muted_labels(self) -> None:
            for label in (getattr(self, "_bili_detail", None),
                          getattr(self, "_dy_detail", None)):
                if label is not None:
                    label.setStyleSheet(muted_qss())

        def _on_theme_combo_changed(self, _index: int) -> None:
            """选中即预览：立即生效，配置文件由自动保存（500ms debounce）写回。"""
            if self._syncing_theme:
                return
            set_theme(self._selected_theme_name())

        def _selected_theme_name(self) -> str:
            """把主题下拉的当前显示名转回稳定 key。"""
            idx = self.theme.currentIndex()
            names = theme_names()
            if 0 <= idx < len(names):
                return names[idx]
            return resolve_theme(self.theme.currentText())

        @staticmethod
        def _set_combo(combo: ComboBox, value: str) -> None:
            idx = combo.findText(value)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        def _notify_combo_set(self, value: str) -> None:
            """Map the config value to a combo index without round-tripping text.

            The combo shows Chinese labels (``"成功完成"`` etc.) so we
            can't reuse :meth:`_set_combo`'s text lookup — we go by the
            *index* into :attr:`_NOTIFY_LABELS` derived from the value.
            Anything outside the known set falls through to the first
            option (``"success"``), matching the AppConfig default.
            """
            try:
                idx = self._NOTIFY_VALUES.index(value)
            except ValueError:
                idx = 0
            self.notify_on_completion.setCurrentIndex(idx)

        def _notify_combo_value(self) -> str:
            """Read the combo selection back as a config value."""
            idx = self.notify_on_completion.currentIndex()
            if 0 <= idx < len(self._NOTIFY_VALUES):
                return self._NOTIFY_VALUES[idx]
            return "success"

        # ---------------------------------------------------- 账号

        async def _refresh_account_status_async(self) -> None:
            try:
                self._bili_status = await bilibili_status()
                self._douyin_status = await douyin_status()
            except Exception as exc:   # noqa: BLE001
                logger.warning("账号状态检测失败: %s", exc)
            self._refresh_account_status()

        def _refresh_account_status(self) -> None:
            if self._bili_status is not None:
                self.bili_status_label.setText(
                    f"B 站：{self._bili_status.short_label()}"
                )
            else:
                self.bili_status_label.setText("B 站：未知（点击右上角刷新）")
            if self._douyin_status is not None:
                self.dy_status_label.setText(
                    f"抖音：{self._douyin_status.short_label()}"
                )
            else:
                self.dy_status_label.setText("抖音：未知（点击右上角刷新）")

        def _logout_platform(self, platform: str, label: str) -> None:
            """登出共用主体：删 cookie → toast → 刷新状态。

            确认框留给调用方（_on_*_logout），这里只做不可逆动作之后的
            收尾，方便测试直接调。
            """
            from ..auth_actions import logout
            ok, message = logout(platform)
            if ok:
                toast_success(self, f"{label}已登出", message)
            else:
                toast_error(self, f"{label}登出失败", message)
            _spawn_account_refresh(self)

        def _on_bilibili_logout(self) -> None:
            from qfluentwidgets import MessageBox
            box = MessageBox(
                "登出 B 站？",
                "将删除本地 Cookie 文件（~/.doubi/cookies/ 下），"
                "不影响远端账号。重新扫码或导入 Cookie 即可再登录。",
                self.window(),
            )
            box.yesButton.setText("登出")
            box.cancelButton.setText("取消")
            if box.exec():
                self._logout_platform("bilibili", "B 站")

        def _on_douyin_logout(self) -> None:
            from qfluentwidgets import MessageBox
            box = MessageBox(
                "登出抖音？",
                "将删除本地 Cookie 文件（~/.doubi/cookies/ 下），"
                "不影响远端账号。重新扫码或导入 Cookie 即可再登录。",
                self.window(),
            )
            box.yesButton.setText("登出")
            box.cancelButton.setText("取消")
            if box.exec():
                self._logout_platform("douyin", "抖音")

        def _on_bilibili_qr_login(self) -> None:
            from ...ui.dialogs.login_dialog import build_bilibili_login_dialog
            cls = build_bilibili_login_dialog()
            dlg = cls(self.window())
            dlg.exec()
            _spawn_account_refresh(self)

        def _on_bilibili_import(self) -> None:
            src, _ = QFileDialog.getOpenFileName(
                self, "选择 B 站 Cookie 文件",
                str(Path.home() / ".doubi" / "cookies"),
                "Cookie 文件 (*.txt *.json);;全部 (*)",
            )
            if not src:
                return
            try:
                ok, msg = import_bilibili_cookies(Path(src))
            except Exception as exc:   # noqa: BLE001
                self._toast(False, "导入失败", str(exc))
                return
            self._toast(ok, "B 站 Cookie" if ok else "B 站 Cookie 失败", msg)
            _spawn_account_refresh(self)

        def _on_douyin_browser_login(self) -> None:
            from ...ui.dialogs.login_dialog import build_douyin_browser_dialog
            cls = build_douyin_browser_dialog()
            dlg = cls(self.window())
            dlg.exec()
            _spawn_account_refresh(self)

        def _on_douyin_import(self) -> None:
            src, _ = QFileDialog.getOpenFileName(
                self, "选择抖音 Cookie 文件",
                str(Path.home() / ".doubi" / "cookies"),
                "Cookie 文件 (*.txt *.json);;全部 (*)",
            )
            if not src:
                return
            try:
                ok, msg = import_douyin_cookies(Path(src))
            except Exception as exc:   # noqa: BLE001
                self._toast(False, "导入失败", str(exc))
                return
            self._toast(ok, "抖音 Cookie" if ok else "抖音 Cookie 失败", msg)
            _spawn_account_refresh(self)

        def _toast(self, ok: bool, title: str, msg: str) -> None:
            """账号 / Cookie 反馈的薄包装——保留 ok 语义。0.3.7 改为调 helper。"""
            if ok:
                toast_success(self, title, msg)
            else:
                toast_error(self, title, msg)

        # ---------------------------------------------------- auto-save

        def _wire_auto_save(self) -> None:
            """把「用户改动」信号全部接到 debounce 计时器上。

            LineEdit 用 ``textEdited`` 而不是 ``textChanged``：程序化
            ``setText``（如 ``_load_from_cfg`` 回填）不该触发写盘，
            ``textEdited`` 只对用户输入（含粘贴）发信号。ComboBox /
            SwitchButton 没有这种区分，靠 ``_auto_save_armed`` 标志挡住
            构造期的程序化赋值——它们的 ``setChecked`` / ``setCurrentIndex``
            都发生在 ``__init__`` 里 arm 之前。

            主题下拉**故意不挡**外部同步：导航栏循环切主题经
            ``_sync_theme_combo`` 程序化改下拉框，那是真实的用户动作，
            自动保存让它持久化——旧行为「导航栏切主题要进设置页点保存
            才记住」在自动保存时代是反直觉的。
            """
            line_edits = (self.output_root, self.filename_template,
                          self.proxy, self.concurrent, self.rate_limit,
                          self.sniff_duration, self.sniff_user_agent)
            for w in line_edits:
                w.textEdited.connect(self._schedule_auto_save)
            combos = (self.container, self.max_quality, self.theme,
                      self.language, self.notify_on_completion)
            for w in combos:
                w.currentIndexChanged.connect(self._schedule_auto_save)
            switches = (self.database, self.prompt_before_download,
                        self.clipboard_watch,
                        self.write_nfo, self.write_danmaku,
                        self.write_subtitles,
                        self.sniff_enabled, self.sniff_headless,
                        self.sniff_auto_play)
            if hasattr(self, "update_check_on_startup"):
                switches = switches + (self.update_check_on_startup,)
            if hasattr(self, "maccms_enabled"):
                switches = switches + (self.maccms_enabled,
                                       self.maccms_douban_enabled)
            for w in switches:
                w.checkedChanged.connect(self._schedule_auto_save)

        def _schedule_auto_save(self, *_args) -> None:
            """任意改动重置 500ms 倒计时——连续输入只落最后一次盘。"""
            if not self._auto_save_armed:
                return
            self._save_timer.start()

        def _auto_save(self) -> None:
            """debounce 到期：静默写盘 + 广播配置。

            成功不弹常规 toast——连续调整设置时提示会刷屏；失败照样弹，
            磁盘出问题时用户必须看得到。唯一例外是语言：它是唯一改完
            **不能**立即生效的字段（已渲染控件不重译），静默过去用户会
            以为切坏了，所以这种情况弹一次轻提示。
            """
            if self._write_config():
                logger.info("settings auto-saved to %s", DEFAULT_CONFIG_PATH)
                if self._language_changed:
                    toast_warning(
                        self, "语言已保存",
                        "重启应用后对全界面生效；其余设置已保存。",
                    )

        # ----------------------------------------------------- save

        def _on_save(self) -> None:
            """「立即保存」按钮：跳过 debounce 马上写盘，带成功提示。"""
            self._save_timer.stop()
            if self._write_config():
                tail = ("语言将在重启后对全界面生效。"
                        if self._language_changed else
                        "改动即时生效或下次下载时生效。")
                toast_success(
                    self, "设置已保存",
                    f"已写入 {DEFAULT_CONFIG_PATH}。{tail}",
                )
                logger.info("settings saved to %s (manual)", DEFAULT_CONFIG_PATH)

        def _write_config(self) -> bool:
            """收集全部控件值 → 写回 config.yml → 刷新内存配置 → 推副作用。

            手动保存与自动保存共用这一条路，保证两条入口写出的配置
            逐字节一致。成功后：从磁盘重载 ``self._cfg``（控件值经过
            归一化，重载保证内存与磁盘逐字段一致）、经
            :attr:`configSaved` 广播给主窗口转发的各页面、嗅探配置
            注入 ``GenericAdapter``。返回 ``False`` 表示写盘失败
            （已记日志 + toast）；成功时 ``self._language_changed``
            记录语言是否变动（唯一需重启才全界面生效的字段）。
            """
            try:
                import yaml
            except ImportError:
                toast_error(self, "无法保存", "缺少 pyyaml 依赖。")
                return False

            # 必须用 to_dict() 而不是 asdict()：后者保留 Path 对象，
            # yaml.safe_dump 无法表示，会 RepresenterError。
            data = self._cfg.to_dict()
            data["output_root"] = self.output_root.text().strip() or "./Downloaded"
            data["filename_template"] = self.filename_template.text() or "{title}_{item_id}"
            data["container"] = self.container.currentText()
            data["max_quality"] = self.max_quality.currentText()
            data["proxy"] = self.proxy.text().strip() or None
            try:
                data["concurrent_jobs"] = max(1, int(self.concurrent.text() or 3))
            except ValueError:
                data["concurrent_jobs"] = 3
            # 分片并发夹 1–16：过高会把第三方 CDN 打进不稳定状态
            # （yt-dlp 并发分片下载器实测在长传输后段死锁过），过低没意义。
            if hasattr(self, "fragments"):
                try:
                    data["concurrent_fragments"] = min(
                        16, max(1, int(self.fragments.text() or 4))
                    )
                except ValueError:
                    data["concurrent_fragments"] = 4
            data["rate_limit"] = self.rate_limit.text().strip() or None
            data["database"] = self.database.isChecked()
            data["prompt_before_download"] = self.prompt_before_download.isChecked()
            data["clipboard_watch"] = self.clipboard_watch.isChecked()
            if hasattr(self, "close_to_tray"):
                data["close_to_tray"] = self.close_to_tray.isChecked()
            data["notify_on_completion"] = self._notify_combo_value()
            data["write_nfo"] = self.write_nfo.isChecked()
            data["write_danmaku"] = self.write_danmaku.isChecked()
            data["write_subtitles"] = self.write_subtitles.isChecked()

            # 检查更新开关（卡内 SwitchButton；缺失视为默认开——老测试
            # 构造的 page 可能没走到 _build_update_card）。
            data["update_check_on_startup"] = getattr(
                self, "update_check_on_startup", None
            ) is None or self.update_check_on_startup.isChecked()

            # 影视卡开关（卡缺失时保持现有值——老测试的 page 不一定建卡）。
            if hasattr(self, "maccms_enabled"):
                data["maccms_enabled"] = self.maccms_enabled.isChecked()
            if hasattr(self, "maccms_douban_enabled"):
                data["maccms_douban_enabled"] = self.maccms_douban_enabled.isChecked()

            # 通用嗅探。时长夹到 5–60：低于 5 秒基本抓不到 m3u8（页面还没起播），
            # 高于 60 秒用户会以为程序卡死。非法输入回落到默认 15。
            data["sniff_enabled"] = self.sniff_enabled.isChecked()
            try:
                data["sniff_duration_sec"] = min(60, max(5, int(self.sniff_duration.text() or 15)))
            except ValueError:
                data["sniff_duration_sec"] = 15
            data["sniff_headless"] = self.sniff_headless.isChecked()
            data["sniff_auto_play"] = self.sniff_auto_play.isChecked()
            data["sniff_user_agent"] = self.sniff_user_agent.text().strip()

            theme_name = self._selected_theme_name()
            data["theme"] = theme_name
            # 主题在 _on_theme_combo_changed 里已经实时应用过；只有当前
            # 生效主题与选择不一致时才补一刀（老 _on_save 的兜底语义）。
            # set_theme 没有同名早退，无条件调用会让每次自动保存都整页
            # 重刷一遍。
            if theme_name != current_theme_name():
                set_theme(theme_name)

            # 语言：写入配置即可。运行时 ``set_language`` 虽然可用，但已渲染
            # 的控件不会重译，切了反而半中半英——所以语言改动要重启才对
            # 全界面生效，这个差异在 _auto_save / _on_save 里提示。
            from ..i18n import available_languages, language_labels
            lang_labels = language_labels()
            lang_idx = self.language.currentIndex()
            if 0 <= lang_idx < len(lang_labels):
                langs = available_languages()
                data["language"] = langs[lang_idx]
            language_changed = data["language"] != self._cfg.language

            cfg_path = DEFAULT_CONFIG_PATH
            try:
                # 先 dump 到内存再落盘：open(..., "w") 会立即截断文件，
                # 若 dump 在写入过程中失败，用户的旧配置就被清空了。
                text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                cfg_path.write_text(text, encoding="utf-8")
            except Exception as exc:   # noqa: BLE001
                logger.exception("settings save failed")
                toast_error(self, "保存失败", f"{exc}")
                return False

            # 从刚写好的文件重载整份 AppConfig：控件值里做过归一化
            # （并发数夹底、时长夹 5-60），重载保证内存与磁盘逐字段一致，
            # 也避免逐字段手抄产生漂移。
            self._cfg = load_config(None)

            # 嗅探配置要立即在本进程生效，否则用户改完时长还得重启才看得到
            # 变化。重新注入兜底适配器，就等于走了一遍启动时的
            # ``GenericAdapter.set_config``。
            try:
                from ...platforms.generic import GenericAdapter
                GenericAdapter.set_config(self._cfg)
            except Exception:  # noqa: BLE001 - 注入失败不该阻断保存
                logger.exception("failed to push sniff config to GenericAdapter")
            self.sniffConfigChanged.emit(
                self._cfg.sniff_enabled, self._cfg.sniff_duration_sec
            )

            # 广播整份新配置：parse / search / hot / history 各自持有
            # 构造期的独立快照，不广播的话它们的「下次下载」读的还是旧值。
            self.configSaved.emit(self._cfg)

            # 给生效提示用的差异记录（语言改动需重启，见 _auto_save）。
            self._language_changed = language_changed
            return True

        def _on_open_cookies_dir(self) -> None:
            cookies_dir = Path(self.cookies_dir_label.text())
            cookies_dir.mkdir(parents=True, exist_ok=True)
            try:
                if sys.platform.startswith("win"):
                    os.startfile(str(cookies_dir))   # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(cookies_dir)])
                else:
                    subprocess.Popen(["xdg-open", str(cookies_dir)])
            except Exception as exc:   # noqa: BLE001
                logger.warning("open cookies dir failed: %s", exc)
                toast_error(self, "打开失败", f"请手动前往 {cookies_dir}。")

    return SettingsPage, SettingsPage
