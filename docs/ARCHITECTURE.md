# DouBi 架构说明

> 基准：**0.3.9（2026-10-05）**。版本演进里程碑见 [CHANGELOG.md](CHANGELOG.md)；开发约定与模块要点见 [DEVELOPMENT.md](DEVELOPMENT.md)。

## 1. 分层

```text
┌──────────────────────────────────────────────────────────────┐
│ 入口层（可互换，共享同一套 core）                              │
│   cli/        doubi（17 子命令：下载 / 采集 / 平台 / 运行）                │
│   ui/         doubi-gui（PySide6 Fluent，7 套主题包）        │
│                theme.py = token 表 + set_theme 全局广播      │
│                i18n.py  = JSON 词表 + tr() 模块级翻译（0.3.4 起）│
│                locales/ = zh_CN.json / en.json 词表          │
│   server/     doubi-serve（FastAPI REST）                    │
│   mcp/        doubi-mcp（stdio JSON-RPC）                    │
├──────────────────────────────────────────────────────────────┤
│ core/（平台无关内核）                                         │
│   models.py        MediaItem / Stream / DownloadJob / ...   │
│                    needs_expansion() 统一容器判定（0.3.3 起） │
│   registry.py      PlatformRegistry（自注册）                 │
│   pipeline.py      解析 → 容器展开 → 下载 → 记录             │
│   naming.py        文件名模板渲染 + 净化                     │
│   engine_loader.py build_default_pipeline(cfg) 按配置选引擎  │
│   storage/         database.py / file_layout.py /           │
│                    manifest.py / migrate.py                 │
│   auth/            browser_login.py（Playwright）            │
├──────────────────────────────────────────────────────────────┤
│ engines/（传输层，可按配置切换）                               │
│   yt_dlp.py        YtDlpEngine（默认，解析+下载一体）          │
│   aria2.py         Aria2Engine（0.3.0 起，多线程分片下载后端）│
├──────────────────────────────────────────────────────────────┤
│ platforms/（平台适配器，自注册）                               │
│   douyin/    adapter   URL 分类 → 容器展开 → MediaItem             │
│              webapi    签名 Web API                          │
│              sign/     签名栈：abogus / websign / ms_token /     │
│                        tt_wid                                │
│              strategies / live / auth / api / url / models   │
│   bilibili/  adapter / api / auth / strategies / url /              │
│              qr_login / wbi                                  │
│              （0.3.0 起 url.py 识别 live.bilibili.com 直播）  │
│   youtube/  adapter / url（URL 分类 + yt-dlp extract_info）   │
│   maccms/   adapter（MacCMS 详情 URL → 容器；0.5.0 起）       │
│   generic / ytdlp_generic（priority=-1/-2 兜底链）            │
└──────────────────────────────────────────────────────────────┘
```

### 1.1 MacCMS 影视聚合（0.5.0，BeyondTV 基础功能移植）

```text
doubi/maccms/（平台无关，四端共享）
  catalog.py   纯函数：vod 归一化 / 多线路 play_url 解析 /
               跨源去重 / HTML 详情 m3u8 提取 / 豆瓣清洗
  client.py    httpx 异步：聚合搜索（并行+隔离+缓存）/ 详情
               （JSON→JSON备→HTML→跨源兜底）/ 豆瓣发现 / 分享页
               媒体解析（SSRF 黑名单，无内容转发）
  sources.py   ~/.doubi/maccms_sources.json 持久化 + 内置 20 源
               种子 + 失败熔断（3 次 / 5 分钟）
  media.py     VodItem/Episode → MediaItem 桥接：
               m3u8 → extra["is_hls"] → M3u8Engine
               mp4 → extra["is_direct_video"] → DirectHttpEngine
               分享页 → ensure_resolvable() 入队前抓页解析
```

影视页（GUI `ui/pages/media.py`，Ctrl+6）：豆瓣热门卡片墙 + 聚合
搜索表格 + 选集弹窗 → 共享 TaskManager。设置在「设置 → 影视」卡
（`maccms_enabled` / `maccms_douban_enabled` 进 AppConfig；源清单
是数据，即时落盘 `maccms_sources.json`）。

## 2. 核心数据流

```text
URL → PlatformRegistry.detect() → adapter.parse(url)
   → MediaItem（单条）或容器（USER/FAVLIST/MIX，children=[]）
   → pipeline.process_url():
        容器?（item.needs_expansion() —— 0.3.3 起统一判定）
             → adapter.expand(strategy) → process_batch(children)
        单条? → naming.set_item_output_template(item)
              → engine.download(item, options)   # yt-dlp 或 aria2
              → Database.record_download()        # media_item 表
              → ManifestWriter.record()           # JSONL 追加
```

**引擎选择**：`build_default_engine(cfg)` 按 `cfg.engine` 选择。
默认 `yt-dlp`（解析+下载一体）；选 `aria2` 时 `Aria2Engine` 只对有
`item.extra["direct_url"]` 的 item 生效（纯下载器，不解析网页），其余回退 yt-dlp。
详见 §12 与 [DEVELOPMENT.md](DEVELOPMENT.md) §7.3。

**B 站「带分类的合集」是三层嵌套**（view API 的 `data.ugc_season`），GUI 解析页按需逐层展开：

```text
season（合集）
└── sections[].title      分类   ← 容器，不可直接下载
    └── episodes[]        分集   ← 各自是独立 BV
        └── pages[]       分P    ← 同一 BV 内的多个 p
```

判定规则：**必须用 `len(sections) > 1`**。无分类的普通合集也带 `ugc_season`，但 `sections`
只有一项且 title 恒为「正片」——用 `season is not None` 会把普通合集误判成带分类合集。

**抖音合集（mix）是单层容器**：`douyin.com/collection/{mix_id}` 或
`iesdouyin.com/share/mix/detail/{mix_id}/` 分享链 → `MediaType.MIX` 壳（children 解析时不填）。
yt-dlp **没有**抖音合集/用户页抽取器，展开完全走签名 Web API
（`platforms/douyin/webapi.py`，a_bogus 签名 + 反爬重试，详见 [DEVELOPMENT.md](DEVELOPMENT.md) §14.6）。
因为 `is_container()` 只看 children 非空，pipeline 的容器判定统一收敛为
`item.needs_expansion()`（0.3.3 起）——它同时覆盖「children 非空」和
「`media_type ∈ CONTAINER_MEDIA_TYPES`（USER/MIX/FAVLIST 等）」两种情况，
替代了过去散落在 pipeline 里的 `is_container() or media_type in (USER, MIX)` 写法。
这也是 B 站 LIST 合集的同一形态。

关键约定：

- **平台无关**：core 不认识任何平台 URL 或 API；所有平台知识都在 `platforms/<name>/`。
- **引擎无关**：core 不认识 yt-dlp；`Engine` ABC 是唯一接口。
- **`MediaItem.output_template`**：pipeline 在下载前渲染好的文件名基名（含标题/作者/日期净化），引擎只追加 `.%(ext)s`。
- **存储两轨**：SQLite（机器查询）+ JSONL manifest（人可读）同时写，互不替代。
- **AppConfig → DownloadOptions 搬运链是硬边界**：引擎、`file_layout`、pipeline 只认
  `DownloadOptions`，**从不回读 `AppConfig`**。CLI 从命令行参数直构造 options；GUI 的
  `parse.py::_build_options()`、REST 的 `server/app.py::_build_options()` 是两端唯一
  搬运点，漏一个字段等于这个开关在那一端是死的。两端都有
  `test_build_options_covers_every_shared_config_field` 守着，新字段漏转会立刻红测。

  **overrides 叠加层**：GUI 的「下载前选项弹窗」用
  `dataclasses.replace(_build_options(), **overrides)` 叠加用户临时修改的 4 个字段
  （画质 / 容器 / 缩略图 / JSON），不绕进 `_build_options` 内部。详见
  [DEVELOPMENT.md](DEVELOPMENT.md) §13.8。

## 3. 多形态统一

| 形态 | 入口 | 依赖 | 说明 |
|---|---|---|---|
| CLI | `doubi` | 无额外 | `download / auth / live / migrate / platforms` |
| GUI | `doubi-gui` | PySide6 + qfluentwidgets + qasync | qasync 把 asyncio loop 跑在 Qt 主线程 |
| REST | `doubi-serve` | fastapi + uvicorn | JobManager 内存任务队列，TTL + cap 剪枝；默认绑 `127.0.0.1` + 可选 token 鉴权 |
| MCP | `doubi-mcp` | 无（stdlib） | 行分隔 JSON-RPC 2.0，stdout 只写协议 |

## 4. 登录体系

* Cookie 落盘约定：`~/.doubi/cookies/{douyin,bilibili}.txt`（Netscape 格式），yt-dlp 通过 `cookiefile` 直接消费。
* B 站两条路：扫码 + Playwright 自动抓取（`URLChangeLogin` 等 URL 变化）或 `--import cookies.txt`。
* 抖音：Playwright `CookieSetLogin` 轮询 4 个关键 cookie（ttwid/msToken/passport_csrf_token/odin_tt）。
* 兼容旧 douyin-downloader 的 `config/cookies.json`（`--legacy-json`）。
* `auth/status` 通过平台 user-info 接口验证登录态（B 站 `/x/web-interface/nav`、抖音 user/info/self）。

## 5. 存储 schema（doubi.db）

```text
media_item      (platform, item_id) PK · title/author_id/author_name/
                cover_url/duration/publish_time/media_type/payload/
                last_download_time/last_save_dir/extra
task            task_id PK · platform/status/total/succeeded/failed/
                started_at/finished_at/config_snapshot
increment_checkpoint  (platform, user_id, mode) PK · last_item_id/last_check_time
pending_task    task_id PK · platform/item_id/title/source_url/
                media_type/options_snapshot/created_at    ← 跨进程恢复
```

**`pending_task`** 表记录「已入队但未完成」的任务，供 GUI 重启后恢复。任务完成或取消时删除对应行；`options_snapshot` 是 `DownloadOptions` 的 JSON 编码快照，保证恢复后与原任务用同一份下载选项。详见 [DEVELOPMENT.md](DEVELOPMENT.md) §13.2.1。

旧库迁移：`doubi migrate --from douyin --path dy_downloader.db --into doubi.db`（B 站：`--from bilibili`，best-effort）。

## 6. 输出布局

```text
<output_root>/
├── download_manifest.jsonl
└── {platform}/{author}/{media_type}/
    └── {date}_{title}_{item_id}/
        ├── *.mp4 / *.mkv
        ├── *.(cover|avatar).jpg
        ├── *.info.json
        └── *_room.json           # live 录制时
```

模板可配：`DownloadOptions.output_dir_template` / `filename_template`。

**侧车文件（sidecars）** 与主视频并排落盘，默认全关，按需打开：

```text
<output_root>/
├── download_manifest.jsonl
└── {platform}/{author}/{media_type}/
    └── {date}_{title}_{item_id}/
        ├── *.mp4 / *.mkv                         # 主视频（container 选项）
        ├── *.(cover|avatar).jpg                  # write_thumbnail
        ├── *.info.json                           # write_metadata_json
        ├── *.nfo                                 # write_nfo（Kodi/Jellyfin 格式）
        ├── *.vtt                                 # write_subtitles（yt-dlp 产出）
        └── *.xml                                 # write_danmaku（B站，platforms 层独立下载）
```

- **字幕**走 yt-dlp 的 `writesubtitles` / `writeautomaticsub` / `subtitleslangs`，由引擎直接产出（可适用于任何平台）。
- **弹幕** 是 B 站专属，不走引擎：platforms 层在 `adapter.post_download` 钩子中按**分P 的 cid**（而非 BV 号）调用官方端点 `fetch_danmaku_xml` → `write_danmaku` 落盘。原因：弹幕是分P级资源，有单独接口，天然装不进 yt-dlp 选项。
- **NFO**（Kodi/Jellyfin 刮削）在 `core/storage/nfo.py`，由 pipeline 在主视频完成后写出，与平台无关。
- **断点续传**：`resume=True` 时 yt-dlp 开 `continuedl`，且 `.part` / `.ytdl` 中间文件只在完成后清理；取消（协作式）也不清它们，保证后续 resume 可以接上。
  **跨进程恢复**：GUI 重启后会读 `pending_task` 表，询问用户是否恢复未完成任务——恢复出来的任务一律是 `paused` 状态（不自动开下），`.part` 文件仍在磁盘上，用户确认后断点续传。详见 [DEVELOPMENT.md](DEVELOPMENT.md) §13.2.1。

**合集会额外铺开目录层级**，由 `core/storage/file_layout.py` 依据 `item_leaf_parts()` 生成，与 `naming.py` 的职责严格分离：

```text
bilibili/{author}/video/
└── {合集名}/{分类名}/{分集名}/
    └── {分集名}_{BV号}_P007.mp4      ← _P007 是分P序号
```

- **`naming.render_filename()` 只产 basename，绝不输出路径分隔符。** 往 naming 里加目录前缀会与 file_layout 叠加，导致合集名出现两层（踩过的坑，勿回退）。
- 分P序号由 yt-dlp 模板 `%(playlist_index&_P{:03d}|)s` 生成——单集（`playlist_index=None`）时该段渲染为空串，完全向后兼容；写成 `_P%(playlist_index)03d` 会在单集时得到丑陋的 `_PNA`。
- 合集共享目录时，断点检测 `already_downloaded_on_disk()` 必须传 `basename`，否则同目录下任何一个已完成文件都会让整个合集被误判为已下载。

## 7. 任务生命周期（暂停 / 继续 / 取消）

`TaskManager` 跑在 GUI 页面内部，使用同一个 `asyncio` loop（qasync 桥接 Qt）。
核心 API：`add()` / `pause(task_id)` / `resume(task_id)` / `pause_all()` / `resume_all()`
/ `remove(task_id)`。

### 为什么取消只能是协作式

`YtDlpEngine.download` 的主体是 `await asyncio.to_thread(self._download_sync, ...)`。
`Task.cancel()` 只能在下一个 await 点触发，而已进入引擎线程内部的传输**再也不会
回到事件循环**。所以中断只能**靠轮询**：把一个 `cancel_check` 回调塞进
`DownloadOptions`，yt-dlp 的 progress hook 每一个进度 tick 都调它，返回 `True`
就抛 `DownloadCancelled` 退出。

### 双机制停止

```text
TaskManager.pause(task_id)
    ├── 1. _stop_attempt(task_id):
    │       ├── flag.stopped = True        ← 已进引擎线程的传输：下一个 progress tick 必停
    │       └── task.cancel()             ← 还卡在并发信号量排队上的：立刻离开 asyncio
    └── 2. 同步改 status / 发 task_progress 信号（UI 立刻响应，不等下一个 tick）
```

只靠 `task.cancel()` 会丢正在传输的那一批；只靠 flag 会漏掉还没进引擎的。两者缺一不可。

### 停止标志按「尝试」持有，不是按 task_id

暂停时，旧的工作线程可能**仍在引擎内部，还没看到 flag**；如果 resume() 直接复用同一个 flag 并清掉它，旧线程会在稍后的 tick 中发现 flag=False，误以为可以继续——两个线程（旧 + 新 resume 出来的）就会**同时写一个 `.part` 文件，互相损坏数据**。

因此：每次 `_spawn()` 都造一个新的 `_StopFlag`，塞进 `replace(options, cancel_check=flag)` 并在 `_flags[task_id] = flag` 处只保留**当前这一次尝试**。旧尝试看到 flag 停下时，它的句柄在 `_forget()` 里必须先判 `self._tasks.get(task_id) is task`，否则会把新尝试的句柄一起清理掉——这是**陈旧尝试守卫**。

### 协作停止的结果判据

引擎自己吞掉了 `DownloadCancelled`，不会往外抛异常，`download()` 结束后只给一个 `ok is False`。但失败也是 `ok is False`，所以必须区分：

```text
ok = await asyncio.to_thread(self.engine.download, ...)
if flag.stopped and not ok:
    status = paused              ← 真的被暂停了
elif not ok:
    status = failed              ← 传输失败
else:
    status = succeeded           ← 完成（flag.stopped 可能是一个迟到的暂停）
```

关键：`not ok` 不能省。一个**已经传完**的文件，下一秒才看到暂停 flag，如果只看 `flag.stopped` 会把它误标成 `paused`，然后永远无事可做（死锁）。

### `paused` 是非终态

它：

1. 保留 `_active[task_id]` 的位置（终态会移走，释放 slot 给更多并发）；
2. 保留磁盘上的 `.part` / `.ytdl`，这样 resume 才能真续传，而不是从头再来。

要丢弃任务（含 part 文件）用 `remove()`，不是 `pause()`。

## 8. 主题的全局生效链路

`ui/theme.py` 是**唯一的颜色真相源**：7 套 `ThemePack`，每套自带一张完整 token 表（`bg_base` / `bg_layer` / `text_primary` / `border` / 语义色…）和自己的明度 `dark`。没有独立的「亮/暗/跟随系统」开关——明度是主题包的属性，不是正交维度。

### 为什么不能只调 `setTheme()`

qfluentwidgets 只有 `Theme.LIGHT` / `Theme.DARK` 两套内置色板，`setThemeColor()` 又只改强调色。**两个 API 加起来也表达不了 7 套底色**，所以 `set_theme()` 必须在它们之上再补四步，才能让「每一处颜色」都跟着主题走：

```text
set_theme(name)
    ├── 1. setTheme(DARK/LIGHT)     ← 按 pack.dark 定明度，让库内控件走对的分支
    ├── 2. setThemeColor(accent)    ← 强调色
    ├── 3. 两个 monkey patch        ← 必须早于任何刷新
    │       ├── CardWidget / SimpleCardWidget 的自绘取色 → 接到 token
    │       └── styleSheetManager.register → 让「切换之后」才创建的控件也拿到新色
    ├── 4. _apply_app_qss(pack)     ← 全局 QSS 覆盖原生控件
    ├── 5. _apply_window_background + _refresh_fluent_widgets（含关 Mica）
    └── 6. _notify()                ← 通知订阅者重刷把颜色烘进了 stylesheet 的控件
```

顺序是硬约束：第 3 步早于第 5 步，否则卡片重算底色时取到的还是库里硬编码的 `QColor(255,255,255,170)`。五层失效点的完整根因与判据见 [DEVELOPMENT.md](DEVELOPMENT.md) §13.4.2。

### 广播为什么是「订阅」而不是「遍历控件树」

有些控件把颜色**烘进了自己的 stylesheet**（Qt 里控件自身样式表优先级高于 `QApplication` 全局样式表，全局只是兜底），单靠铺 QSS 刷不动它们。所以 `theme.py` 维护一份回调表，`subscribe_theme(widget, cb)`：

- 回调随 `widget.destroyed` 自动摘除，页面销毁后不留悬挂引用；
- `_notify()` 逐个调用并**吞掉单个回调的异常**——一个页面刷新失败不能让其余页面停在旧色；
- 同时挂到 qfluentwidgets 的 `qconfig.themeChanged`，这样第三方或系统直接调 `setTheme()` 时自绘颜色也能跟上。

### 启动与持久化

`app.py`：`theme_name = args.theme or load_config(None).theme`，因此优先级为 `--theme` > `DOUBI_THEME` > `~/.doubi/config.yml` > 内置默认。`set_theme()` 在启动时**故意调两次**：第一次在建窗口之前（让各页面构造时就能读到 token），但那时还没有顶层窗口可刷底色，所以建完窗口后必须再调一次。

落盘只发生在设置页的「保存设置」（`_on_save()` 写 `data["theme"]`）；下拉框选中和导航栏画笔按钮都只是**即时预览，不写配置**。

## 9. 图标管线

图标有三种形态，对应三个文件 + 一个角色：

| 文件 | 角色 | 运行时 | 谁来读 |
| --- | --- | --- | --- |
| `ui/resources/icon.svg` | 设计源稿（含 filter / clipPath） | 不参与渲染 | 设计参考 |
| `ui/resources/icon_template.svg` | 渲染模板（QtSvg 安全子集 + 7 个换色锚点） | **是** | QtSvg |
| `ui/resources/icon.png` | 1024px 兜底位图 | QtSvg 不可用时 | Qt |
| `ui/resources/icon.ico` | 多档位 .ico（16/32/48/64/128/256） | 操作系统 | **打包后**的 .exe 资源段 |

```text
当前主题主色
   ↓
icon_palette(accent) → 7 色调色板
   ↓
icon_svg(accent) → 一次正则替换换色
   ↓
render_icon_pixmap(size) → QtSvg 矢量渲染
   ↓
load_app_icon(sizes) → 装填到 QIcon 8 档
   ↓
setWindowIcon + setWindowIcon on QApplication
   ↓
windowIconChanged 信号 → 标题栏 / 任务栏 / Alt+Tab 同步换色
```

**主题感知**：标题栏图标 / 关于对话框 / 登录对话框 / 闪屏的图标**全部**跟着主题走——切到「深海」会看到青绿底 + 薄荷脸的豆比，切到「高对比」会看到亮黄底 + 深色脸的豆比。**豆比紫主题特殊**：它本身就是从图标反推的，`_active_accent()` 检测到 `name == "doubi"` 时返回 `None`，让图标走品牌原色——否则用主色 `#f59e6a` 二次推导会让图标偏色、丢原图味道。

**主窗口图标放大**：qfluentwidgets `FluentTitleBar.setIcon` 把 pixmap 尺寸写死 18px。`main_window._enlarge_titlebar_icon(TITLEBAR_ICON_SIZE=28)` 断开旧信号、改用 28px 闭包；切主题时新闭包自动被信号触发，不会再被 18px 覆盖。

**关键设计取舍**：

- **矢量优先，PNG 是兜底**。`render_icon_pixmap` 走 QtSvg，**16px 标题栏图标和 256px 闪屏图标同样锐利**。PNG 仅在 QtSvg 不可用时兜底。
- **不强制依赖 PIL**。`build_ico.py` 手写 ICONDIR / ICONDIRENTRY，绕开 `Pillow 12.3.0 + Python 3.13 + Windows` 的 `STATUS_STACK_BUFFER_OVERRUN` 崩溃。
- **`BRAND_PALETTE` 与模板字面量逐字一致**。换色是一次正则替换，锚点要是不一致会漏色——`test_icon_template_exists_and_holds_all_anchors` 守这条。

详细技术细节（QtSvg 滤镜 bug / 7 套主题预览图 / 任务栏图标资源嵌入）见 [ICONS.md](ICONS.md)。

## 10. i18n 基础设施

`ui/i18n.py` 是**模块级翻译函数**，不绑 Qt 的 `QObject.tr()`——因为 CLI / REST / 日志也需要翻译，而它们不在 `QObject` 继承树里。

### 为什么不用 Qt `.ts` / `.qm` 工具链

| 维度 | Qt `.ts/.qm` | 本项目 JSON 词表 |
| --- | --- | --- |
| 构建 | `lupdate` 扫源码 → `lrelease` 编译，两步依赖工具链 | 无构建步骤，JSON 直接读 |
| 调用点 | 必须 `QObject` 子类内 `self.tr()` | 任何代码 `from ..i18n import tr; tr("key")` |
| 覆盖面 | GUI 专用，CLI / REST 用不了 | GUI / CLI / REST / 日志通用 |
| 词表格式 | XML（`.ts`）/ 二进制（`.qm`） | JSON，人能直接读改 |
| 切语言 | `QTranslator` 加载，需重 emit `LanguageChange` | `set_language(lang)`，全局立即生效 |

### 核心机制

```text
translate(key, **kwargs)
    ↓ 查当前语言词表 _tables[current]
    ↓ 没找到 → 回退 _tables[zh_CN]（源语言）
    ↓ 还没找到 → 返回 key 本身（漏译不崩，最坏显示 key）
    ↓ str.format(**kwargs)（占位符支持）
```

- **词表位置**：`ui/locales/{zh_CN,en}.json`，首次访问时加载并缓存。
- **回退顺序**：当前语言 → `zh_CN`（源语言/兜底）→ key 原样返回。
- **GUI 切语言需重启**：已渲染的 Qt 控件不会自动重译（Qt `.qm` 方案也做不到，除非逐个 `retranslateUi`）。所以 `language` 和 `database_path` / `theme` 一样属于「重启生效」档，设置页会提示。
- **新增字符串**：往 `locales/zh_CN.json` 和对应语言文件加同一把 key，不需改 `i18n.py`。
- **测试守卫**：`test_i18n.py` 要求非源语言覆盖源语言全部 key，漏译会红测。

### 已迁移的字符串

本次只迁移了导航标签 / 窗口标题 / tooltip 等核心可见字符串。其余 UI 字符串（状态文案、对话框文本等）后续按词表 key 逐步迁移即可，基础设施已就绪。

## 11. B 站直播录制

### 三层架构

直播录制走和点播同一套 pipeline，区别只在三层适配：

| 层 | 改动 | 文件 |
| --- | --- | --- |
| **URL 识别** | 新增 `BilibiliURLType.LIVE`，匹配 `live.bilibili.com/{room_id}`（含 `h5/`、`blanc/` 前缀和查询参数） | `platforms/bilibili/url.py` |
| **类型映射** | `LIVE → MediaType.LIVE`；适配器 `url_patterns` 和 `supported_media_types` 收录 LIVE；`_classify_media_type` 识别 yt-dlp 的 `BiliBiliLive` extractor | `platforms/bilibili/adapter.py`、`api.py` |
| **引擎适配** | 直播流不设 `merge_output_format`（HLS 无片尾，中途 remux 会失败）；`live_from_start=True`（从开播时间点时移录制）；`fragment_retries=10`（断流重连） | `engines/yt_dlp.py::_build_opts` |

### 直播与点播的本质区别

| 维度 | 点播 | 直播 |
| --- | --- | --- |
| 流形态 | 完整文件 | HLS 分片，无片尾 |
| `merge_output_format` | 设 `mp4` / `mkv`，结束时 remux | **不设**——直播中途 remux 会失败 |
| 时移 | 不适用 | `live_from_start` 从开播点开始录 |
| 断流 | `fragment_retries=3` | `fragment_retries=10`（直播断流常见） |
| 取消 | 协作式 `cancel_check` | 同（复用 `YtDlpEngine` 机制） |

### 测试边界

本次落地的是「识别 + 路由 + 引擎参数」三层，每一层都纯函数可单测（`test_bilibili_adapter.py` +8 例）。真实直播循环（断流重连、时移边界、房间状态查询）需要真实直播流才能端到端验证，留给集成测试。

## 12. aria2 多线程引擎

### 角色定位

aria2 是**纯下载器**（不解析网页），与 yt-dlp 互补：

| 引擎 | 解析网页 | 多线程分片 | 适用 |
| --- | --- | --- | --- |
| `YtDlpEngine`（默认） | ✓ yt-dlp extract_info | 单连接 | 默认，平台覆盖最广 |
| `Aria2Engine` | ✗ 只接 `direct_url` | ✓ 多连接 | 大文件 / 慢源加速 |

### 工作流

```text
item.extra["direct_url"] 存在?
    ├── 是 → Aria2Engine.supports() = True
    │        → addUri([direct_url], aria2_opts)
    │        → 轮询 tellStatus(gid) 上报进度
    │        → cancel_check 触发时 remove(gid)
    └── 否 → supports() = False → pipeline 回退 YtDlpEngine
```

### RPC 协议

aria2 守护进程通过 JSON-RPC 2.0 over HTTP 控制：

| 方法 | 用途 |
| --- | --- |
| `aria2.addUri(uris, options)` | 加任务，返回 GID |
| `aria2.tellStatus(gid)` | 查进度（`completedLength` / `totalLength` / `status`） |
| `aria2.remove(gid)` | 取消任务 |

生产用 `_HttpxAria2Client`（基于 httpx，直接发 JSON-RPC）；测试用注入式 Mock 客户端（`Aria2RpcClient` Protocol），不依赖 aria2 二进制。

### 配置

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `engine` | `yt-dlp` | 引擎选择：`yt-dlp` / `aria2` |
| `aria2_rpc_url` | `http://127.0.0.1:6800/jsonrpc` | aria2 RPC 端点 |
| `aria2_secret` | `None` | RPC token（可选） |

未知引擎名回退 yt-dlp，避免配置写错让应用起不来。

### 参数映射

`Aria2Engine._build_options()` 把 `DownloadOptions` 映射成 aria2 参数：

| DownloadOptions | aria2 参数 |
| --- | --- |
| `concurrent_fragments` | `split` + `max-connection-per-server` |
| `rate_limit` | `max-download-limit`（透传 `5M` 格式） |
| `proxy` | `all-proxy` |
| `user_agent` | `user-agent` |
| `resume` | `continue` |

## 13. 抖音签名采集层

抖音 web API 有签名风控，而 yt-dlp **没有合集 / 用户作品 / 搜索 / 收藏夹的抽取器**，所以这些容器类内容靠不了下载引擎，DouBi 自建了一套签名管线。

### 13.1 分层

```text
  入口层（CLI / GUI / MCP）
        │  只调 adapter，不碰签名
        ▼
  容器展开层   adapter.py + strategies.py
        │  URL 分类 → 选策略 → 调 webapi 枚举 → 归一化成 MediaItem
        ▼
  数据获取层   webapi.py（DouyinWebAPI）
        │  唯一出口：_request_json（重试 + 反爬判定）
        ▼
  签名层       sign/abogus.py + sign/websign.py + sign/ms_token.py + sign/tt_wid.py
        │  a_bogus（query+UA+指纹） / msToken / ttwid
        ▼
  传输层       httpx + aiohttp
```

**边界很硬**：签名逻辑永远不向上泄露到 adapter 以上；adapter 也不直接拼 query。唯一例外是纯函数（`extract_mix_ref` / `format_mix_title` / `pick_live_quality`）——它们无 IO，放模块级可以被 CLI / MCP / 测试共用，不算泄露。

### 13.2 一次采集的完整路径

```text
宿主传入 URL
  → url.classify_douyin_url()            # URL → 类型（video / mix / user / live / challenge…）
  → registry.detect() → DouyinAdapter
  → adapter.parse()
      ├─ 单条 → webapi.get_video_detail() → aweme_to_media_item()
      └─ 容器 → 返回带 children=[] 的 MediaItem（needs_expansion() 为真）
  → pipeline 发现容器 → adapter.collection_of(item)
      → strategies 选路 → webapi.iter_*() 分页枚举
      → 逐条归一化为 MediaItem（source_url = /video/{id}）
  → 每条 MediaItem 交给 engines/yt_dlp.py 下载
```

**签名只在「列举」阶段用，下载阶段不用**——所以 `aweme_to_media_item` 必须把 `source_url` 写成 canonical `https://www.douyin.com/video/{aweme_id}`，否则 yt-dlp 认不出来。

### 13.3 为什么不把签名推给 yt-dlp

yt-dlp 的抖音抽取器只覆盖**单条视频**。推它去拿合集 / 搜索等容器会落到 generic fallback（2026.08 版离线 `ie.suitable()` 验证）——它不会报错，只会拿回一堆无关内容，这种静默降级比直接报错难排查得多。另外一个硬限制是**无法影响签名参数**：a_bogus 要求 query + UA + 指纹三者一致，yt-dlp 不提供插手点。适配器只能做到「自己拿列表」。

### 13.4 设计约束

1. **所有请求走 `_request_json` 单一出口**——重试、反爬判定、日志只实现一遍。
2. **新端点必须同步加进 `DOUYIN_SIGNED_PATHS`**——漏了就拿不到数据。
3. **空 ID 不发请求**——调用方传空参是 bug，发出去只会烧风控预算。
4. **失败不静默**——宁可报「没查到」，不给看起来成功的假结果（空 ref 不回落用户输入）。
5. **移植只移调用链上的代码**——上游存在死代码（xGnarly / device_id）与空壳（hashtag / slides），移植死代码 ≠ 移植功能。

### 13.5 测试边界

签名层与 webapi 层全部用**真实响应快照**（脱离网络）测试，测试不打真实请求。只有「签名结构与白名单完整性」和「分页状态机」在测试里断言，平台真实返回值不做硬断言（会随风控变）。

---

## 14. 引擎路由与子进程监督

### 14.1 两层路由

一个 item 最终由谁下载，由两条路由叠加决定（`core/engine_loader.py` + `core/pipeline.py::_select_engine`）：

```text
item 进 pipeline
  → 第一层：extra_engines 依次试 supports()，第一个命中即接手
      1. Nm3u8dlEngine   （嗅探 HLS 首选，原生二进制处理 AES/ChaCha20/master）
      2. M3u8Engine      （ffmpeg 下载，aiohttp 分片兜底）
      3. DirectHttpEngine（真视频直链 .mp4/.webm）
      4. DouyinSignedEngine（抖音单条视频：签名取 CDN 直链再下）
  → 都不命中
  → 第二层：默认引擎（cfg.engine：yt-dlp / aria2）
```

平台适配器（抖音 / B 站 / YouTube）解析出的 item 走默认引擎；嗅探层
打标的裸 m3u8（`is_hls`）与直链（`is_direct_video`）由专职引擎截获。
Nm3u8dlEngine 二进制不在（`is_available=False`）时自动让位 M3u8Engine。

**抖音是唯一的例外**（0.5.4 起）：yt-dlp 的 `DouyinIE` 用未签名的
`/aweme/v1/web/aweme/detail/` 拿元数据，被抖音 Argus 风控插件拦成
`403 Uifid Not Found`，yt-dlp 误报成「需要新鲜 cookie」。所以抖音视频
由 `DouyinSignedEngine` 接管——它走本仓自带的签名栈（msToken 实抓 +
`a_bogus` + `x-secsdk-web-signature`）拿 CDN 直链，再交给
`DirectHttpEngine` 下载（直链必须带 `Referer`）。详见
`engines/douyin_signed.py` 与 `platforms/douyin/playurl.py`。

### 14.2 子进程监督器（`engines/_subproc.py`）

nm3u8dl / m3u8 的全部子进程都从 `run_supervised_subprocess` 一个口出，
它把三件易错的事收敛成一处：

1. **输出看门狗 + keepalive 通道**（0.4.3）：stdout 静默超过
   `watchdog_seconds`（默认 180s）先轮询 `keepalive` 探针——返回真值
   就重置计时器。动机：N_m3u8DL-CLI 的「二进制合并 + MuxFastStart」
   与 ffmpeg 的 moov 搬迁阶段 stdout 零输出可持续数分钟，但输出文件
   在持续变大；不区分「静默在生产」与「静默在冻结」，看门狗会误杀，
   管线自动重试后表现为「下载到 100% 又从头来」。引擎用
   `make_dir_activity_keepalive(out_dir)` 快照目录（文件数, 总字节数）：
   磁盘有变化 = 活着；真冻结一个 tick 后照杀。首次调用只建基线。
2. **CREATE_NO_WINDOW**（0.4.2）：GUI 是 windowed 无控制台进程，
   Windows 给控制台子进程分配新终端 → 下载时黑色窗口反复弹。
   win32 上默认注入 `CREATE_NO_WINDOW`，显式传 `creationflags` 时不覆盖。
3. **协作取消**：`cancel_check` 每次 read 前检查，触发即 terminate，
   防孤儿孙进程；`\r`/`\n` 双分隔切行交给调用方的 `on_chunk`。

### 14.3 自动重试（`pipeline.py`）

`build_default_pipeline` 开启自动重试（`max_retries` 默认 1）。
三条硬规则：① `ok is False` 与异常都触发重试（yt-dlp 把所有失败收敛
成 return False）；② 退避 sleep 放在并发信号量**外**，不占槽位；
③ 引擎经进度钩子报出的具体错误（HTTP 403 等）要带进重试消息，
不给用户一句笼统的「engine returned False」。用户主动取消不重试。
