"""影视页（BeyondTV 基础功能移植）— 热门影视 + 聚合搜索 + 下载。

界面刻意保持简单（用户需求原话：「一个热门影视和搜索界面，可以
下载视频」）：

* **热门**：豆瓣发现（电影 / 剧集切换 + 热门标签），海报卡片墙，
  点卡片把片名填进搜索框（与 BeyondTV 「点击填入搜索」同语义）；
* **搜索**：关键词并行查询已启用的 MacCMS 采集站，跨源去重后
  以表格展示；
* **下载**：双击 / 右键结果 → 拉详情选集 → 入队既有
  :class:`~doubi.ui.task_manager.TaskManager`，m3u8 / mp4 直链由
  对应引擎自动接管（复用 DouBi 全部下载能力）。

相关设置（源启停 / 检测 / 自定义源）在「设置 → 影视」卡。
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("doubi.ui.pages.media")

#: 海报卡片尺寸（px）。竖版海报 2:3，卡片宽 112。
POSTER_W = 112
POSTER_H = 156
CARD_W = 124
GRID_COLUMNS = 6


def build_media_widgets():
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QPixmap
    from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
    from PySide6.QtWidgets import (
        QAbstractItemView,
        QDialog,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QListWidget,
        QListWidgetItem,
        QScrollArea,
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
        SimpleCardWidget,
        TableWidget,
    )

    from ...core.config import load_config
    from ..feedback import toast_error, toast_info, toast_success, toast_warning
    from ..theme import SPACE_LG, SPACE_MD, SPACE_SM, muted_qss, subscribe_theme
    from ..widgets import (
        build_empty_state,
        build_error_state,
        build_loading_state,
        build_page_header,
        build_stat_chip,
    )

    # ---------------------------------------------------------- 海报卡

    class PosterCard(SimpleCardWidget):
        """豆瓣发现的一张海报卡：图 + 片名 + 评分。点击回填搜索词。"""

        def __init__(self, subject: dict, on_click, parent=None) -> None:
            super().__init__(parent)
            self._subject = subject
            self._on_click = on_click
            self.setFixedSize(CARD_W, POSTER_H + 52)
            self.setCursor(Qt.PointingHandCursor)
            self._build_ui()
            self._load_poster()

        def _build_ui(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(6, 6, 6, 6)
            layout.setSpacing(4)
            self._poster = QLabel(self)
            self._poster.setFixedSize(POSTER_W, POSTER_H)
            self._poster.setAlignment(Qt.AlignCenter)
            self._poster.setText("加载中…")
            layout.addWidget(self._poster, 0, Qt.AlignHCenter)
            title = QLabel(self._subject.get("title", ""), self)
            title.setWordWrap(True)
            title.setMaximumHeight(30)
            title.setToolTip(self._subject.get("title", ""))
            layout.addWidget(title)
            info = f"★ {self._subject.get('rating', '暂无')}"
            rating = QLabel(info, self)
            rating.setStyleSheet(muted_qss())
            layout.addWidget(rating)

        def mouseReleaseEvent(self, event) -> None:  # noqa: N802 — Qt 命名
            if event.button() == Qt.LeftButton:
                self._on_click(self._subject)
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def _load_poster(self) -> None:
            url = self._subject.get("poster") or ""
            if not url.lower().startswith(("http://", "https://")):
                self._poster.setText("无海报")
                return
            self._nam = QNetworkAccessManager(self)
            req = QNetworkRequest(QUrl(url))
            # 豆瓣图片 CDN（img*.doubanio.com）有防盗链：无 Referer 返回
            # 418，带 movie.douban.com 的 Referer 才 200（实测 2026-12）。
            # UA 一并带上 Chrome 标识，避免被按客户端过滤。
            req.setRawHeader(b"Referer", b"https://movie.douban.com/")
            req.setRawHeader(
                b"User-Agent",
                b"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                b"(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            )
            reply = self._nam.get(req)
            reply.finished.connect(lambda: self._on_poster(reply))

        def _on_poster(self, reply: QNetworkReply) -> None:
            try:
                data = reply.readAll()
                if data.isEmpty():
                    self._poster.setText("无海报")
                    return
                pixmap = QPixmap()
                if pixmap.loadFromData(bytes(data)):
                    self._poster.setPixmap(pixmap.scaled(
                        POSTER_W, POSTER_H,
                        Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation,
                    ))
                else:
                    self._poster.setText("无海报")
            except Exception:  # noqa: BLE001 — 海报失败不影响主流程
                self._poster.setText("无海报")
            finally:
                reply.deleteLater()

    # ---------------------------------------------------------- 选集弹窗

    class EpisodeDialog(QDialog):
        """详情 + 选集勾选 + 入队确认。"""

        def __init__(self, movie, parent=None) -> None:
            super().__init__(parent)
            self.setWindowTitle(f"{movie.title} · 选集下载")
            self.resize(460, 520)
            self._movie = movie
            layout = QVBoxLayout(self)
            layout.setSpacing(SPACE_SM)
            meta = QLabel(
                f"{movie.title}　·　{movie.source}　·　{movie.year}"
                f"{'　·　★' + movie.rating if movie.rating else ''}"
                + (f"　·　{movie.remarks}" if movie.remarks else ""),
                self,
            )
            meta.setWordWrap(True)
            layout.addWidget(meta)
            desc = QLabel(movie.description or "", self)
            desc.setWordWrap(True)
            desc.setStyleSheet(muted_qss())
            desc.setMaximumHeight(90)
            layout.addWidget(desc)

            self._list = QListWidget(self)
            for i, ep in enumerate(movie.episodes):
                item = QListWidgetItem(f"{i + 1:02d}. {ep.title}  ({ep.line or '默认线路'})")
                item.setData(Qt.UserRole, i)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                self._list.addItem(item)
            layout.addWidget(self._list, 1)

            btn_row = QHBoxLayout()
            self._all_btn = PushButton("全选", self)
            self._none_btn = PushButton("全不选", self)
            self._all_btn.clicked.connect(lambda: self._set_all(Qt.Checked))
            self._none_btn.clicked.connect(lambda: self._set_all(Qt.Unchecked))
            btn_row.addWidget(self._all_btn)
            btn_row.addWidget(self._none_btn)
            btn_row.addStretch(1)
            self._download_btn = PrimaryPushButton("下载选中集", self)
            self._download_btn.clicked.connect(self.accept)
            self._cancel_btn = PushButton("取消", self)
            self._cancel_btn.clicked.connect(self.reject)
            btn_row.addWidget(self._cancel_btn)
            btn_row.addWidget(self._download_btn)
            layout.addLayout(btn_row)

        def _set_all(self, state) -> None:
            for i in range(self._list.count()):
                self._list.item(i).setCheckState(state)

        def selected_indices(self) -> list[int]:
            out = []
            for i in range(self._list.count()):
                item = self._list.item(i)
                if item.checkState() == Qt.Checked:
                    out.append(item.data(Qt.UserRole))
            return out

    # ---------------------------------------------------------- 主页面

    class MediaPage(QWidget):
        def __init__(self, parent: Optional[QWidget] = None):
            super().__init__(parent)
            self.setObjectName("mediaPage")
            self._cfg = load_config(None)
            self._results: list = []
            self._subjects: list[dict] = []
            self._task_manager = None
            #: 豆瓣发现翻页游标。每页 16 条，豆瓣接口 page_start 上限 150
            #: （client 层夹紧），所以共 9 页循环。「换一批」+1，切分类 /
            #: 标签归零——之前永远请求 page_start=0，按钮点了没反应。
            self._hot_page = 0
            self._build_ui()
            subscribe_theme(self, lambda: None)
            # 首次显示时才拉豆瓣热门（懒加载，避免启动就出网）。
            self._hot_loaded = False

        # ---- public API ------------------------------------------

        def set_task_manager(self, manager) -> None:
            self._task_manager = manager

        def refresh_config(self, cfg) -> None:
            douban_enabled = self._cfg.maccms_douban_enabled
            self._cfg = cfg
            self._refresh_hot_visibility()
            # 豆瓣热门从关到开：重置懒加载游标，下次显示时重新拉取。
            if not douban_enabled and cfg.maccms_douban_enabled:
                self._hot_loaded = False

        # ---- UI ------------------------------------------

        def _build_ui(self) -> None:
            PageHeader = build_page_header()
            EmptyState = build_empty_state()
            ErrorState = build_error_state()
            LoadingState = build_loading_state()
            StatChip = build_stat_chip()

            outer = QVBoxLayout(self)
            outer.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
            outer.setSpacing(SPACE_MD)

            self._header = PageHeader(self)
            self._header.set_title("影视")
            self._header.set_subtitle(
                "热门影视与关键词搜索（MacCMS 采集源）。双击结果选集下载；"
                "源管理在「设置 → 影视」。"
            )
            self.search_btn = PrimaryPushButton("搜索", self)
            self.search_btn.clicked.connect(self._on_search)
            self._header.add_action(self.search_btn)
            outer.addWidget(self._header)

            # ---- 搜索输入条 ----
            row = QHBoxLayout()
            row.setSpacing(SPACE_SM)
            self._keyword = LineEdit(self)
            self._keyword.setPlaceholderText("搜索影片名称（回车或点「搜索」）")
            self._keyword.returnPressed.connect(self._on_search)
            row.addWidget(self._keyword, 1)
            outer.addLayout(row)

            # ---- 热门区（豆瓣发现） ----
            self._hot_card = SimpleCardWidget(self)
            hot_layout = QVBoxLayout(self._hot_card)
            hot_layout.setContentsMargins(SPACE_MD, SPACE_MD, SPACE_MD, SPACE_MD)
            hot_layout.setSpacing(SPACE_SM)
            hot_row = QHBoxLayout()
            hot_row.setSpacing(SPACE_SM)
            self._kind_tabs = SegmentedWidget(self._hot_card)
            self._kind_tabs.addItem(routeKey="movie", text="电影")
            self._kind_tabs.addItem(routeKey="tv", text="剧集")
            self._kind_tabs.setCurrentItem("movie")
            self._kind_tabs.currentItemChanged.connect(self._on_kind_changed)
            hot_row.addWidget(self._kind_tabs)
            self._tag_combo = ComboBox(self._hot_card)
            self._tag_combo.currentIndexChanged.connect(self._on_tag_changed)
            hot_row.addWidget(self._tag_combo, 1)
            self._hot_refresh_btn = PushButton("换一批", self._hot_card)
            self._hot_refresh_btn.clicked.connect(self._on_hot_next_page)
            hot_row.addWidget(self._hot_refresh_btn)
            hot_layout.addLayout(hot_row)

            self._hot_scroll = QScrollArea(self._hot_card)
            self._hot_scroll.setWidgetResizable(True)
            self._hot_scroll.setFrameShape(QScrollArea.NoFrame)
            self._hot_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self._hot_scroll.setFixedHeight(POSTER_H + 110)
            self._hot_grid_holder = QWidget(self._hot_scroll)
            self._hot_grid = QGridLayout(self._hot_grid_holder)
            self._hot_grid.setContentsMargins(0, 0, 0, 0)
            self._hot_grid.setSpacing(SPACE_SM)
            self._hot_scroll.setWidget(self._hot_grid_holder)
            hot_layout.addWidget(self._hot_scroll)
            self._hot_hint = QLabel("", self._hot_card)
            self._hot_hint.setStyleSheet(muted_qss())
            hot_layout.addWidget(self._hot_hint)
            outer.addWidget(self._hot_card)

            # ---- 状态条 ----
            stats_row = QHBoxLayout()
            stats_row.setSpacing(SPACE_MD)
            self._stat_hits = StatChip(self)
            self._stat_hits.set_kind("running")
            self._stat_hits.set_label("本次命中")
            stats_row.addWidget(self._stat_hits, 1)
            outer.addLayout(stats_row)

            # ---- 主体：表格 ↔ 空态/加载/错误 ----
            self._stack = QStackedWidget(self)
            self.table = TableWidget(self)
            self.table.setColumnCount(5)
            self.table.setHorizontalHeaderLabels(["片名", "来源", "年份", "评分", "备注"])
            self.table.verticalHeader().hide()
            self.table.setWordWrap(False)
            self.table.setEditTriggers(TableWidget.NoEditTriggers)
            self.table.setSelectionBehavior(TableWidget.SelectRows)
            self.table.setSelectionMode(QAbstractItemView.SingleSelection)
            self.table.verticalHeader().setDefaultSectionSize(32)
            self.table.setContextMenuPolicy(Qt.CustomContextMenu)
            self.table.customContextMenuRequested.connect(self._on_table_context_menu)
            self.table.doubleClicked.connect(self._on_row_download)
            self._stack.addWidget(self.table)

            self._empty_state = EmptyState(self)
            self._empty_state.set_text(
                "尚未搜索",
                "在上方输入片名并回车；热门影视点卡片可直接填入搜索词。",
            )
            self._stack.addWidget(self._empty_state)

            self._error_state = ErrorState(self)
            self._stack.addWidget(self._error_state)

            self._loading_state = LoadingState(self)
            self._loading_state.set_message("正在搜索…")
            self._stack.addWidget(self._loading_state)

            self._stack.setCurrentWidget(self._empty_state)
            outer.addWidget(self._stack, 1)

        def showEvent(self, event) -> None:  # noqa: N802 — Qt 命名
            super().showEvent(event)
            if not self._hot_loaded and self._cfg.maccms_douban_enabled:
                self._hot_loaded = True
                self._load_hot()

        def _refresh_hot_visibility(self) -> None:
            self._hot_card.setVisible(bool(self._cfg.maccms_douban_enabled))

        # ---- 豆瓣热门 ------------------------------------------

        def _run_async(self, coro) -> None:
            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                loop.create_task(coro)
            else:
                asyncio.run(coro)

        def _on_kind_changed(self, *_args) -> None:
            self._hot_page = 0
            self._load_hot()

        def _on_tag_changed(self, *_args) -> None:
            self._hot_page = 0
            self._load_hot()

        def _load_hot(self) -> None:
            if not self._cfg.maccms_douban_enabled:
                self._refresh_hot_visibility()
                return
            self._refresh_hot_visibility()
            kind = self._kind_tabs.currentRouteKey() or "movie"
            tag = self._tag_combo.currentData() or self._tag_combo.currentText() or "热门"
            page_start = (self._hot_page % 9) * 16

            async def _do():
                from ...maccms import douban_subjects, douban_tags

                try:
                    tags_payload = await douban_tags(kind)
                except Exception:  # noqa: BLE001 — 标签拉不到用默认
                    tags_payload = {"tags": [], "fallback": True}
                subjects_payload = await douban_subjects(
                    kind, tag, page_start=page_start, page_limit=16,
                )
                return tags_payload, subjects_payload

            def _done(fut) -> None:

                try:
                    tags_payload, subjects_payload = fut.result()
                except Exception as exc:  # noqa: BLE001
                    self._hot_hint.setText(f"热门加载失败：{exc}")
                    return
                tags = tags_payload.get("tags") or []
                current = self._tag_combo.currentData() or self._tag_combo.currentText()
                self._tag_combo.blockSignals(True)
                self._tag_combo.clear()
                for t in tags:
                    self._tag_combo.addItem(str(t), userData=str(t))
                if current:
                    idx = self._tag_combo.findData(current)
                    if idx >= 0:
                        self._tag_combo.setCurrentIndex(idx)
                self._tag_combo.blockSignals(False)
                notice = subjects_payload.get("error") or subjects_payload.get("notice") or ""
                subjects = subjects_payload.get("subjects") or []
                if notice:
                    self._hot_hint.setText(notice)
                elif subjects_payload.get("fallback"):
                    self._hot_hint.setText("豆瓣接口暂时不可用。")
                else:
                    self._hot_hint.setText("")
                self._populate_hot(subjects)

            import asyncio

            task = None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                task = loop.create_task(_do())
            else:
                asyncio.run(_do())  # 离线测试场景：跑完即弃
                return
            task.add_done_callback(_done)

        def _on_hot_next_page(self) -> None:
            """「换一批」：翻到下一页豆瓣发现（9 页循环）。"""
            self._hot_page += 1
            self._load_hot()

        def _populate_hot(self, subjects: list[dict]) -> None:
            self._subjects = list(subjects)
            # 清空旧卡片
            while self._hot_grid.count():
                item = self._hot_grid.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()
            for i, subject in enumerate(self._subjects):
                card = PosterCard(
                    subject,
                    on_click=self._on_poster_clicked,
                    parent=self._hot_grid_holder,
                )
                self._hot_grid.addWidget(card, i // GRID_COLUMNS, i % GRID_COLUMNS)
            for c in range(GRID_COLUMNS):
                self._hot_grid.setColumnStretch(c, 0 if c < GRID_COLUMNS - 1 else 1)
            if not self._subjects:
                self._hot_hint.setText("这一页没有内容，再点一次「换一批」试试。")

        def _on_poster_clicked(self, subject: dict) -> None:
            """点海报 → 片名填入搜索框（与 BeyondTV 同语义）。"""
            title = subject.get("title") or ""
            if not title:
                return
            self._keyword.setText(title)
            self._keyword.setFocus()
            toast_info(self, "已填入搜索词", f"「{title}」— 点「搜索」开始。")

        # ---- 聚合搜索 ------------------------------------------

        def _on_search(self) -> None:
            keyword = self._keyword.text().strip()
            if not keyword:
                toast_warning(self, "需要片名", "请先输入影片名称。")
                return
            self._loading_state.set_message(f"正在并行搜索「{keyword}」…")
            self._loading_state.start()
            self._stack.setCurrentWidget(self._loading_state)
            self.search_btn.setEnabled(False)
            self._keyword.setReadOnly(True)

            async def _do():
                from ...maccms import search_all

                return await search_all(keyword)

            def _done(fut) -> None:
                try:
                    payload = fut.result()
                except Exception as exc:  # noqa: BLE001
                    self._show_error_state(str(exc))
                    return
                self._loading_state.stop()
                self.search_btn.setEnabled(True)
                self._keyword.setReadOnly(False)
                self._results = list(payload.get("results") or [])
                errors = list(payload.get("errors") or [])
                self._stat_hits.set_value(len(self._results))
                skipped = payload.get("skipped") or 0
                if skipped:
                    toast_warning(
                        self, "部分源已熔断跳过",
                        f"{skipped} 个连续失败源本次已跳过，可在设置页重试。",
                    )
                if self._results:
                    self._populate_table()
                    self._stack.setCurrentWidget(self.table)
                else:
                    tail = f"（{len(errors)} 个源失败）" if errors else ""
                    self._empty_state.set_text(
                        "暂无结果",
                        f"没有源返回「{keyword}」{tail}。可到「设置 → 影视」检测内容源。",
                    )
                    self._stack.setCurrentWidget(self._empty_state)

            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                task = loop.create_task(_do())
                task.add_done_callback(_done)
            else:
                try:
                    payload = asyncio.run(_do())
                except Exception as exc:  # noqa: BLE001
                    self._show_error_state(str(exc))
                    return

                class _R:
                    def result(self):
                        return payload

                _done(_R())

        def _show_error_state(self, message: str) -> None:
            self._loading_state.stop()
            self.search_btn.setEnabled(True)
            self._keyword.setReadOnly(False)
            self._error_state.set_text(
                "搜索失败",
                f"{message or '未知错误'}\n请检查网络，或在「设置 → 影视」检测内容源。",
            )
            self._error_state.set_action("重试", self._on_search)
            self._stack.setCurrentWidget(self._error_state)

        def _populate_table(self) -> None:
            from PySide6.QtWidgets import QTableWidgetItem

            self.table.setRowCount(len(self._results))
            for i, m in enumerate(self._results):
                self.table.setItem(i, 0, QTableWidgetItem(m.title))
                self.table.setItem(i, 1, QTableWidgetItem(m.source))
                self.table.setItem(i, 2, QTableWidgetItem(m.year))
                self.table.setItem(i, 3, QTableWidgetItem(m.rating or "—"))
                self.table.setItem(i, 4, QTableWidgetItem(m.remarks or ""))

        # ---- 下载 ------------------------------------------

        def _on_table_context_menu(self, pos) -> None:
            from PySide6.QtWidgets import QMenu

            row = self.table.rowAt(pos.y())
            if row < 0 or row >= len(self._results):
                return
            self.table.setCurrentCell(row, 0)
            menu = QMenu(self.table)
            download = menu.addAction("选集下载…")
            chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
            if chosen is download:
                self._download_result(row)

        def _on_row_download(self, index) -> None:
            self._download_result(index.row())

        def _download_result(self, row: int) -> None:
            """结果行 → 拉详情 → 选集弹窗 → 入队。"""
            if not (0 <= row < len(self._results)):
                return
            movie = self._results[row]
            if self._task_manager is None:
                toast_error(self, "未连接任务管理器", "请在主窗口中打开此页面。")
                return
            self._loading_state.set_message(f"正在获取「{movie.title}」选集…")
            self._loading_state.start()
            self._stack.setCurrentWidget(self._loading_state)

            async def _do():
                from ...maccms import build_episode_item, ensure_resolvable, fetch_detail

                detail = await fetch_detail(movie.id)
                # 入队前把分享页地址（U酷 /share/、极速 /play/ 等）解析成
                # 真实直链；失败的保持原 URL，走引擎失败路径兜底。
                items = []
                for i, ep in enumerate(detail.episodes):
                    child = build_episode_item(detail, ep, i + 1)
                    items.append(await ensure_resolvable(child))
                return detail, items

            def _done(fut) -> None:
                try:
                    detail, items = fut.result()
                except Exception as exc:  # noqa: BLE001
                    self._loading_state.stop()
                    self._stack.setCurrentWidget(self.table)
                    toast_error(self, "获取选集失败", str(exc))
                    return
                self._loading_state.stop()
                self._stack.setCurrentWidget(self.table)
                if not detail.episodes:
                    toast_warning(self, "没有可下载的选集", "该源没有返回播放地址。")
                    return
                # 用详情替换缓存的结果行（选集已就位，再次下载零回源）
                for i, m in enumerate(self._results):
                    if m.id == detail.id:
                        self._results[i] = detail
                dlg = EpisodeDialog(detail, self)
                if not dlg.exec():
                    return
                indices = dlg.selected_indices()
                if not indices:
                    toast_info(self, "未选择任何集", "没有加入下载队列。")
                else:
                    self._enqueue_episodes(items, indices, detail)

            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                task = loop.create_task(_do())
                task.add_done_callback(_done)
            else:
                try:
                    from ...maccms import build_episode_item, ensure_resolvable
                    from ...maccms import fetch_detail as _fd

                    detail = asyncio.run(_fd(movie.id))
                    items = []
                    for i, ep in enumerate(detail.episodes):
                        child = build_episode_item(detail, ep, i + 1)
                        items.append(asyncio.run(ensure_resolvable(child)))
                except Exception as exc:  # noqa: BLE001
                    toast_error(self, "获取选集失败", str(exc))
                    return

                class _R:
                    def result(self):
                        return detail, items

                _done(_R())

        def _enqueue_episodes(self, items: list, indices: list[int], movie) -> None:
            opts = self._build_options()
            queued = 0
            for idx in indices:
                if 0 <= idx < len(items):
                    self._task_manager.add(items[idx], opts)
                    queued += 1
            if queued:
                toast_success(
                    self, "已加入下载队列",
                    f"「{movie.title}」{queued} 集（{movie.source}）",
                )

        def _build_options(self):
            """``AppConfig -> DownloadOptions``（与解析页 / 搜索页同源搬运）。"""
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

    return MediaPage, None
