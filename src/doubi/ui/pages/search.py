"""Search page (0.3.3 / P1-3 + 0.3.4 / UI 完善) — GUI front for ``doubi search``.

CLI had this command since 0.3.2 (M6.49), but the GUI had no entry —
users who only knew the GUI couldn't see the four search channels
(general / video / user / live) at all. 0.3.4 adds a platform tab so
B 站 search (video / user) is reachable from the same page.

Logged-out handling: without cookies, 抖音 returns 403 for most search
endpoints, and B 站 search returns -412 (request intercepted) without
a ``buvid3`` cookie. The page detects these and shows an explicit "去登录"
empty state instead of an empty table.
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("doubi.ui.pages.search")


#: Search platforms surfaced on the page. Order matters: first = default.
#: Module-level so the regression test can lock it down without reaching
#: into the factory's enclosing frame.
PLATFORM_OPTIONS = [
    ("douyin",   "抖音"),
    ("bilibili", "B 站"),
]

#: Search channels per platform. The default channel for a brand-less call
#: lives in :data:`DEFAULT_CHANNEL` keyed by the same platform id.
PLATFORM_CHANNELS: dict[str, list[tuple[str, str]]] = {
    "douyin": [
        ("general", "综合"),
        ("video",   "视频"),
        ("user",    "用户"),
        ("live",    "直播"),
    ],
    "bilibili": [
        ("video",   "视频"),
        ("user",    "用户"),
    ],
}

DEFAULT_CHANNEL: dict[str, str] = {
    "douyin":   "general",
    "bilibili": "video",
}


def _platform_has_cookie(platform: str) -> bool:
    """True if the user has a non-empty default-path cookie file for
    ``platform`` (0.3.9).

    The previous empty-state check used ``cfg.cookies_file``, which is
    ``None`` for users that logged in via the GUI settings page (those
    cookies land at ``~/.doubi/cookies/<platform>.txt`` without ever
    editing ``config.yml``). That asymmetry made every logged-in GUI
    user see 「未登录」 — the symptom reported when the user is clearly
    logged in on the settings page but the search page insists
    otherwise.

    The default-path check matches what
    :class:`DouyinWebAPI` / :class:`BilibiliWebAPI` already do internally
    when ``cookies_file=None`` is passed, so this function and the
    actual call site stay in sync.
    """
    if platform == "douyin":
        from doubi.platforms.douyin.auth import has_cookie_file
    elif platform == "bilibili":
        from doubi.platforms.bilibili.auth import has_cookie_file
    else:
        return False
    try:
        return bool(has_cookie_file())
    except Exception:  # noqa: BLE001
        return False


def build_search_widgets():
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import (
        QApplication,
        QHBoxLayout,
        QLabel,
        QMenu,
        QMessageBox,
        QStackedWidget,
        QVBoxLayout,
        QWidget,
    )
    from qfluentwidgets import (
        ComboBox,
        LineEdit,
        PrimaryPushButton,
        PushButton,
        SegmentedWidget,
        TableWidget,
    )

    from ...core.config import load_config
    from ..feedback import (
        toast_error,
        toast_info,
        toast_success,
        toast_warning,
    )
    from ..theme import (
        SPACE_LG,
        SPACE_MD,
        SPACE_XL,
        muted_qss,
        subscribe_theme,
    )
    from ..widgets import (
        build_empty_state,
        build_error_state,
        build_loading_state,
        build_page_header,
        build_stat_chip,
    )

    class SearchPage(QWidget):
        def __init__(self, parent: Optional[QWidget] = None):
            super().__init__(parent)
            self.setObjectName("searchPage")
            self._cfg = load_config(None)
            self._rows: list[dict] = []
            #: Set by ``main_window`` right after construction. Kept
            #: ``None`` so the page still builds stand-alone (and so the
            #: existing factory-only tests keep working).
            self._task_manager = None
            self._platform = PLATFORM_OPTIONS[0][0]
            self._build_ui()
            subscribe_theme(self, lambda: None)

        # ---- public API ----------------------------------------------

        def set_task_manager(self, manager) -> None:
            """主窗口接线：右键「下载」需要它才能入队。"""
            self._task_manager = manager

        def _build_ui(self):
            PageHeader = build_page_header()
            EmptyState = build_empty_state()
            ErrorState = build_error_state()
            LoadingState = build_loading_state()
            StatChip = build_stat_chip()

            outer = QVBoxLayout(self)
            outer.setContentsMargins(SPACE_XL, SPACE_LG, SPACE_XL, SPACE_LG)
            outer.setSpacing(SPACE_LG)

            self._header = PageHeader(self)
            self._header.set_title("搜索")
            self._header.set_subtitle(
                "在 抖音 / B 站站内按关键词搜索。通道结构与 CLI "
                "`doubi search` 完全对齐。"
            )
            # 主 CTA：与「多选下载」拉开层级
            self.search_btn = PrimaryPushButton("搜索", self)
            self.search_btn.clicked.connect(self._on_search)
            self._header.add_action(self.search_btn)
            # 多选模式按钮（0.3.14 移植自 BiliMusic-Desktop）：切到多选
            # 后表格允许按 Ctrl/Shift 选中多行，底部出现批量操作条。
            self._multiselect_btn = PushButton("多选下载", self)
            self._multiselect_btn.setCheckable(True)
            self._multiselect_btn.setFixedWidth(110)
            self._multiselect_btn.toggled.connect(self._on_multiselect_toggled)
            self._header.add_action(self._multiselect_btn)
            outer.addWidget(self._header)

            # ---- 平台切换 + 通道 ----
            self._platform_tabs = SegmentedWidget(self)
            for value, label in PLATFORM_OPTIONS:
                self._platform_tabs.addItem(routeKey=value, text=label)
            self._platform_tabs.setCurrentItem(PLATFORM_OPTIONS[0][0])
            self._platform_tabs.currentItemChanged.connect(self._on_platform_changed)
            outer.addWidget(self._platform_tabs)

            # ---- 输入条 ----
            row = QHBoxLayout()
            row.setSpacing(SPACE_MD)
            self._keyword = LineEdit(self)
            self._keyword.setPlaceholderText("搜索关键词（中英文都行）")
            self._keyword.returnPressed.connect(self._on_search)
            self._channel = ComboBox(self)
            self._refresh_channel_options(PLATFORM_OPTIONS[0][0])
            row.addWidget(self._keyword, 4)
            row.addWidget(self._channel, 1)
            outer.addLayout(row)

            # ---- 状态条 ----
            stats_row = QHBoxLayout()
            stats_row.setSpacing(SPACE_MD)
            self._stat_hits = StatChip(self)
            self._stat_hits.set_kind("running")
            self._stat_hits.set_label("本次命中")
            stats_row.addWidget(self._stat_hits, 1)
            stats_row.addStretch(3)
            outer.addLayout(stats_row)

            # ---- 主体：表格 ↔ 空态 ----
            self._stack = QStackedWidget(self)
            self.table = TableWidget(self)
            self.table.setColumnCount(4)
            self.table.setHorizontalHeaderLabels(["标题/昵称", "作者", "ID", "详情"])
            self.table.verticalHeader().hide()
            self.table.setWordWrap(False)
            self.table.setEditTriggers(TableWidget.NoEditTriggers)
            self.table.setSelectionBehavior(TableWidget.SelectRows)
            self.table.verticalHeader().setDefaultSectionSize(32)
            self.table.setContextMenuPolicy(Qt.CustomContextMenu)
            self.table.customContextMenuRequested.connect(
                self._on_table_context_menu,
            )
            self._stack.addWidget(self.table)

            self._empty_state = EmptyState(self)
            self._empty_state.set_text(
                "尚未搜索",
                "在上方输入关键词并回车，或点「搜索」。",
            )
            self._stack.addWidget(self._empty_state)

            # 0.3.7：错误占位——区别于「空」和「加载中」。
            # 用 ErrorState 时配一个「重试」按钮，回调当前页面的
            # 重新搜索流程（拿回 keyword 重跑 _on_search）。
            self._error_state = ErrorState(self)
            self._stack.addWidget(self._error_state)

            self._loading_state = LoadingState(self)
            self._loading_state.set_message("正在搜索…")
            self._stack.addWidget(self._loading_state)

            # ---- 多选批量操作条（默认隐藏） ----
            # 借用状态条的 StatChip 位形：标签 + 计数 + 两个动作按钮。
            self._batch_bar = QWidget(self)
            batch_row = QHBoxLayout(self._batch_bar)
            batch_row.setContentsMargins(0, 0, 0, 0)
            batch_row.setSpacing(SPACE_MD)
            self._batch_label = QLabel("已选 0 项", self._batch_bar)
            self._batch_label.setStyleSheet(muted_qss())
            batch_row.addWidget(self._batch_label, 1)
            self._batch_download_btn = PushButton("批量下载选中项", self._batch_bar)
            self._batch_download_btn.clicked.connect(self._on_batch_download)
            batch_row.addWidget(self._batch_download_btn)
            self._batch_cancel_btn = PushButton("退出多选", self._batch_bar)
            self._batch_cancel_btn.clicked.connect(
                lambda: self._multiselect_btn.setChecked(False)
            )
            batch_row.addWidget(self._batch_cancel_btn)
            self._batch_bar.hide()
            outer.addWidget(self._batch_bar)

            outer.addWidget(self._stack, 1)

            self._stack.setCurrentWidget(self._empty_state)

        def _refresh_channel_options(self, platform: str) -> None:
            """按当前平台刷新通道下拉。"""
            self._channel.blockSignals(True)
            self._channel.clear()
            for value, label in PLATFORM_CHANNELS.get(platform, []):
                self._channel.addItem(label, userData=value)
            default = DEFAULT_CHANNEL.get(platform)
            if default is not None:
                for i in range(self._channel.count()):
                    if self._channel.itemData(i) == default:
                        self._channel.setCurrentIndex(i)
                        break
            self._channel.blockSignals(False)

        def _on_platform_changed(self, route_key: str) -> None:
            self._platform = route_key
            self._refresh_channel_options(route_key)

        # ----------------------------------------------------------

        def _on_search(self) -> None:
            keyword = self._keyword.text().strip()
            if not keyword:
                toast_warning(self, "需要关键词", "请先输入搜索关键词。")
                return
            # qfluentwidgets 的 SegmentedWidget.currentItem() 返回
            # SegmentedItem **对象**而非 routeKey 字符串；必须用
            # currentRouteKey()，否则会把对象当平台名传下去。
            platform_route = (
                self._platform_tabs.currentRouteKey()
                or PLATFORM_OPTIONS[0][0]
            )
            # 记住本次实际搜索的平台：右键菜单的 URL 合成依赖它，
            # 而用户完全可能在拿到结果后再切 Tab（切换只刷新通道
            # 下拉，不会重搜）。用「发起搜索时」的平台才不会串台。
            self._platform = platform_route
            # 0.3.7：搜索中切 LoadingState，禁用搜索按钮 + 关键词输入，
            # 失败时切 ErrorState（带「重试」按钮）。
            self._loading_state.set_message("正在搜索…")
            self._loading_state.start()
            self._stack.setCurrentWidget(self._loading_state)
            self.search_btn.setEnabled(False)
            self._keyword.setReadOnly(True)
            try:
                self._run_async(self._run_search(platform_route, keyword))
            except Exception as exc:
                logger.exception("search failed: %s", exc)
                self._show_error_state(str(exc))

        def _show_error_state(self, message: str) -> None:
            """Show the error placeholder with a retry button.

            Used after both sync and async failures. Centralises the
            "stops spinner / re-enables inputs / populates message"
            sequence so we don't repeat it in three places.
            """
            self._loading_state.stop()
            self.search_btn.setEnabled(True)
            self._keyword.setReadOnly(False)
            # 「重试」复用 _on_search()，它会读 self._keyword 里的当前文本。
            self._error_state.set_text(
                "搜索失败",
                f"{message or '未知错误'}\n请检查网络或在「设置 → 账号」登录后重试。",
            )
            self._error_state.set_action("重试", self._on_search)
            self._stack.setCurrentWidget(self._error_state)

        async def _run_search(self, platform: str, keyword: str) -> None:
            from doubi.cli.main import collect_search_async

            channel = self._channel.currentData() or DEFAULT_CHANNEL[platform]
            cookies_file = (
                self._cfg.cookies_file if self._cfg.cookies_file else None
            )
            error_sink: dict = {}
            try:
                rows = await collect_search_async(
                    keyword=keyword,
                    channel=channel,
                    platform=platform,
                    max_count=20,
                    cookies_file=cookies_file,
                    proxy=self._cfg.proxy,
                    timeout=15.0,
                    error_sink=error_sink,
                )
            except Exception as exc:
                # 异步路径上的异常会从 _run_async 抛出，再被 _on_search
                # 的 try/except 接走。这里不需要再做一次。
                self._show_error_state(str(exc))
                return

            # 0.3.7：成功跑完恢复交互态——之前 _on_search 关掉的
            # search_btn / _keyword readOnly 重新放开。
            self._loading_state.stop()
            self.search_btn.setEnabled(True)
            self._keyword.setReadOnly(False)

            self._rows = list(rows or [])
            self._stat_hits.set_value(len(self._rows))
            if self._rows:
                self._populate_table()
                self._stack.setCurrentWidget(self.table)
            else:
                self._show_empty_state(platform, error_sink)
                self._stack.setCurrentWidget(self._empty_state)

        def _show_empty_state(
            self, platform: str, error_sink: dict
        ) -> None:
            """Pick the empty-state message based on real login state and
            the douyin search gate hint (0.3.6 ``verify`` / ``need_login``).
            """
            hint = error_sink.get("hint") or ""

            # 1. 平台被风控门拦了（verify_check）—— 用户确实登录了，
            #    是抖音对搜索端点单独的设备/短信验证拦截。提示措辞
            #    必须区别于"未登录"，否则会误导用户去重新登录。
            #
            #    2026-12-24 实测更新（11 轮实验矩阵，见 CHANGELOG）：
            #    平台已升级为「登录态 + 非真实浏览器环境」的环境级拦截
            #    ——新登录 cookie / 任意 UA / curl_cffi TLS 指纹 / 真
            #    msToken / 新端点全部 verify_check；浏览器里完成验证
            #    也无法回填客户端。诚实文案：说明平台限制 + 给出可用
            #    替代（浏览器搜索 / B 站搜索），不再承诺「验证后重试」。
            if hint == "verify" and platform == "douyin":
                self._empty_state.set_text(
                    "抖音搜索被平台风控拦截",
                    (
                        "抖音已对第三方客户端的搜索接口升级风控：登录态"
                        "请求在非真实浏览器环境下会被直接拦截"
                        "（verify_check），客户端无法绕过。"
                        "请在浏览器打开 douyin.com 直接搜索，"
                        "或先用豆比的 B 站搜索。"
                    ),
                )
                return

            # 2. 平台明确说需要登录（403 / 未登录 cookie）—— 检查
            #    默认 cookie 文件实际存在性而不是 cfg.cookies_file，
            #    因为 GUI 登录流程写 ~/.doubi/cookies/*.txt，
            #    cfg.cookies_file 出厂是 None。0.3.9 修复：之前用
            #    cfg.cookies_file 判定导致登录态永远报"未登录"。
            if hint == "need_login" or not _platform_has_cookie(platform):
                self._empty_state.set_text(
                    "暂无结果（未登录）",
                    (
                        "抖音搜索需要登录态；B 站搜索需要至少 wbi keys。"
                        "请前往「设置 → 账号」登录对应平台后再试。"
                    ),
                )
                return

            # 3. 默认兜底——真没结果 / 关键词不对 / 登录态过期。
            self._empty_state.set_text(
                "暂无结果",
                (
                    "可能是关键词拼写、平台限流或登录态过期。"
                    "请换个关键词或在设置页检查 Cookie。"
                ),
            )

        def _populate_table(self) -> None:
            from PySide6.QtWidgets import QTableWidgetItem

            self.table.setRowCount(len(self._rows))
            for i, row in enumerate(self._rows):
                # 新 schema (0.3.4): ``title`` 直接是字符串；作者在
                # ``row["author"]["name"]`` 或顶层 ``nickname``。
                title = row.get("title") or row.get("nickname") or row.get("word") or ""
                if isinstance(row.get("author"), dict):
                    author = row["author"].get("name") or row["author"].get("mid") or ""
                else:
                    author = row.get("nickname") or row.get("author") or ""
                item_id = (
                    row.get("item_id")
                    or row.get("aweme_id")
                    or row.get("uid")
                    or row.get("room_id")
                    or row.get("mid")
                    or ""
                )
                detail = row.get("share_url") or ""
                self.table.setItem(i, 0, QTableWidgetItem(str(title)))
                self.table.setItem(i, 1, QTableWidgetItem(str(author)))
                self.table.setItem(i, 2, QTableWidgetItem(str(item_id)))
                self.table.setItem(i, 3, QTableWidgetItem(str(detail)))

        # ---- 右键菜单 (0.3.6) ----------------------------------------

        def _context_menu_entries(self, row: dict) -> list[tuple[str, bool]]:
            """纯函数：该行应该出现哪些菜单项、各自是否可用。

            拆出来是为了让「菜单项可用性」可以被单测直接断言——
            不必驱动 Qt 菜单。Qt 侧只负责把结果变成 QAction。
            """
            from ..row_actions import share_url_for

            url = share_url_for(row, self._platform)
            has_url = bool(url)
            return [
                ("下载", has_url and self._task_manager is not None),
                ("复制链接", has_url),
                ("在浏览器中打开", has_url),
            ]

        def _on_table_context_menu(self, pos) -> None:
            # ``QMenu`` / ``QDesktopServices`` / ``QApplication`` 刻意来自
            # 工厂闭包（不是函数内 import）：测试需要一个非模态的 QMenu
            # 子类替换掉 ``exec``，而 shiboken 会绕过 Python 层的
            # ``QMenu.exec = ...`` 直接派发到 C++。唯一可靠的注入点是
            # 闭包 cell —— 与 ``parse.py`` 的右键菜单保持一致。
            row = self.table.rowAt(pos.y())
            if row < 0 or row >= len(self._rows):
                return
            self.table.setCurrentCell(row, self.table.currentColumn())
            record = self._rows[row]
            labels = self._context_menu_entries(record)
            by_label = {label: enabled for label, enabled in labels}

            menu = QMenu(self.table)
            download = menu.addAction("下载")
            copy_link = menu.addAction("复制链接")
            browser = menu.addAction("在浏览器中打开")
            for action in (download, copy_link, browser):
                action.setEnabled(by_label.get(action.text(), False))

            chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
            if chosen is None:
                return

            from ..row_actions import share_url_for

            url = share_url_for(record, self._platform)
            if not url:
                return
            if chosen is copy_link:
                clipboard = QApplication.clipboard()
                if clipboard is not None:
                    clipboard.setText(url)
                    toast_success(self, "已复制链接", url)
            elif chosen is browser:
                QDesktopServices.openUrl(QUrl(url))
            elif chosen is download:
                self._enqueue_row(record, url)

        def _enqueue_row(self, record: dict, url: str) -> None:
            """把一行搜索结果解析成 MediaItem 并入队。

            0.3.6 修正：若这一行解析出来是**容器**（B 站「用户」频道的
            命中会解析成 ``media_type=USER``，下载时会被 pipeline 展开成
            整个 UP 主主页投稿），先确认再入队。单视频行保持一键直达，
            不加多余弹框——否则每次下载都要点两下。
            """
            if self._task_manager is None:
                toast_error(self, "未连接任务管理器", "请在主窗口中打开此页面。")
                return

            async def _do():
                from ..row_actions import build_media_item, row_label
                from ..row_confirm import (
                    confirm_plan,
                    container_is_batch,
                    expected_count,
                )

                item, children = await build_media_item(url)
                targets = children or ([item] if item is not None else [])
                if not targets:
                    toast_error(
                        self, "无法下载",
                        f"没能解析出行内容：{row_label(record) or url}",
                    )
                    return

                if container_is_batch(item, children):
                    plan = confirm_plan(
                        kind="container",
                        label=row_label(record) or url,
                        count=expected_count(item, children),
                    )
                    if not self._confirm(plan):
                        toast_info(
                            self, "已取消",
                            f"{row_label(record) or url} 未加入队列。",
                        )
                        return

                opts = self._build_options()
                for target in targets:
                    self._task_manager.add(target, opts)
                toast_success(
                    self, "已加入下载队列",
                    f"{row_label(record) or url}（{len(targets)} 项）",
                )

            self._run_async(_do())

        def _confirm(self, plan) -> bool:
            """渲染 :class:`ConfirmPlan` 并返回用户是否确认。

            抽成方法是为了让测试能替换掉模态框（offscreen / CI 下没法
            真实点击），同时把「容器必须先问一次」这条规则测到。
            """
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(plan.title)
            box.setText(plan.body)
            yes = box.addButton(plan.confirmed_text, QMessageBox.AcceptRole)
            box.addButton(plan.cancelled_text, QMessageBox.RejectRole)
            box.setDefaultButton(box.buttons()[-1])
            box.exec()
            return box.clickedButton() is yes

        # ---- 多选批量下载 (0.3.14，移植自 BiliMusic-Desktop) ----------

        def _selected_row_indices(self) -> list[int]:
            """当前多选选中的行号（升序去重）。单选模式下返回空表。"""
            if not self._multiselect_btn.isChecked():
                return []
            rows = {index.row() for index in self.table.selectedIndexes()}
            return sorted(rows)

        def _on_multiselect_toggled(self, on: bool) -> None:
            """切多选模式：表格改 ExtendedSelection，显隐操作条。

            关闭时清掉选中，避免残留的高亮行让用户以为还在多选。
            """
            from PySide6.QtWidgets import QAbstractItemView

            self.table.setSelectionMode(
                QAbstractItemView.ExtendedSelection
                if on else QAbstractItemView.SingleSelection
            )
            self._batch_bar.setVisible(on)
            if not on:
                self.table.clearSelection()
                self._batch_label.setText("已选 0 项")
            else:
                self.table.selectionModel().selectionChanged.connect(
                    self._on_batch_selection_changed
                )
                self._refresh_batch_label()

        def _on_batch_selection_changed(self, *_args) -> None:
            self._refresh_batch_label()

        def _refresh_batch_label(self) -> None:
            n = len(self._selected_row_indices())
            self._batch_label.setText(f"已选 {n} 项")
            self._batch_download_btn.setEnabled(n > 0)

        def _on_batch_download(self) -> None:
            """把多选选中的行批量入队。

            流程刻意「先确认条数、再逐条解析」：热搜词行与无直链行在
            解析阶段被跳过并计数，确认框里的数字始终是**可下载行数**，
            与实际入队数一致（热词条确认框的同一教训——数字骗人会
            被当成 bug 报上来）。容器行不再逐行弹确认——批量语义下
            用户已经明确要下这一批，二次弹窗是打扰；展开结果计入
            toast 汇总。
            """
            if self._task_manager is None:
                toast_error(self, "未连接任务管理器", "请在主窗口中打开此页面。")
                return
            rows = self._selected_row_indices()
            if not rows:
                toast_warning(self, "没有选中项", "先按住 Ctrl 点选要下载的行。")
                return

            from ..row_actions import is_hot_word_row, share_url_for

            pending_urls: list[tuple[dict, str]] = []
            skipped = 0
            for r in rows:
                record = self._rows[r]
                if is_hot_word_row(record):
                    skipped += 1
                    continue
                url = share_url_for(record, self._platform)
                if url:
                    pending_urls.append((record, url))
                else:
                    skipped += 1

            if not pending_urls:
                toast_warning(
                    self, "没有可下载项",
                    "选中的行都是热搜词或没有直链，无法批量下载。",
                )
                return

            from ..row_confirm import confirm_multi_select_plan

            plan = confirm_multi_select_plan(len(pending_urls), skipped)
            if not self._confirm(plan):
                return

            async def _do():
                from ..row_actions import build_media_item, row_label

                opts = self._build_options()
                queued = 0
                failed: list[str] = []
                for record, url in pending_urls:
                    try:
                        item, children = await build_media_item(url)
                    except Exception:  # noqa: BLE001 — 单行失败不拖垮整批
                        item, children = None, []
                    targets = children or ([item] if item is not None else [])
                    if not targets:
                        failed.append(row_label(record) or url)
                        continue
                    for target in targets:
                        self._task_manager.add(target, opts)
                    queued += len(targets)
                if queued:
                    tail = (
                        f"，另有 {len(failed)} 项解析失败"
                        if failed else ""
                    )
                    toast_success(
                        self, "批量任务已入队",
                        f"共 {queued} 个视频加入下载队列{tail}。",
                    )
                else:
                    toast_error(
                        self, "批量下载失败",
                        "所有选中项都没能解析出媒体项。",
                    )

            self._run_async(_do())

        def _run_async(self, coro) -> None:
            """在本页既有的「有 loop 就 create_task，没有就 asyncio.run」
            约定下跑一个协程。抽出来是因为右键动作与搜索按钮走的是
            同一套调度规则。
            """
            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                loop.create_task(coro)
            else:
                asyncio.run(coro)

        def _build_options(self):
            """``AppConfig -> DownloadOptions``。

            与解析页同源：解析页的 ``_build_options`` 是唯一出口，
            但它在 ``build_parse_widgets`` 的闭包里拿不到。这里只做
            同一个搬运，字段与解析页保持一致（见
            ``test_build_options_covers_every_shared_config_field``）。
            """
            from ...core.models import DownloadOptions

            cfg = self._cfg
            return DownloadOptions(
                output_root=cfg.output_root,
                output_dir_template=cfg.output_dir_template,
                filename_template=cfg.filename_template,
                container=cfg.container,
                max_quality=cfg.max_quality,
                write_thumbnail=cfg.write_thumbnail,
                write_metadata_json=cfg.write_metadata_json,
                write_nfo=cfg.write_nfo,
                write_danmaku=cfg.write_danmaku,
                write_subtitles=cfg.write_subtitles,
                resume=cfg.resume,
                duplicate_policy=cfg.duplicate_policy,
                database=cfg.database_path if cfg.database else None,
                manifest=cfg.manifest_path,
                proxy=cfg.proxy,
                rate_limit=cfg.rate_limit,
                concurrent_fragments=cfg.concurrent_fragments,
                cookies_file=cfg.cookies_file,
            )

    return SearchPage, None
