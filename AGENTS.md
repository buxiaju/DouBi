# AGENTS.md

> 协作给本仓的 AI agent / 协作者的工程约束。**这是本项目的真源**——
> 任何与下文冲突的对话/记忆/工具建议以此文件为准。`docs/DEVELOPMENT.md`
> 是更详细的设计与流程文档，本文是它的「快查表」。

## 项目速览

- **DouBi（豆比）**：桌面端多平台视频下载助手（Electron-free，纯 Python + Qt6）
- **作者**：buxiaju 个人维护，Windows 10/11 x64 单平台
- **版本真源**：`src/doubi/__init__.py:__version__`（`pyproject.toml` 用
  `dynamic = ["version"]` 读取）
- **当前版本**：见 `__version__` 字段；CHANGELOG 速查表同步更新

## 关键路径

| 用途 | 路径 |
| --- | --- |
| 入口（CLI） | `src/doubi/cli/main.py` |
| 入口（GUI） | `src/doubi/ui/main_window.py` |
| 服务端 | `src/doubi/server/app.py` |
| 平台适配器 | `src/doubi/platforms/{douyin,bilibili}/` |
| 抖音签名 | `src/doubi/platforms/douyin/sign/{abogus,xbogus}.py`（外部移植：JohnserfSeed/f2 + Evil0ctal） |
| 文档 | `docs/{QUICKSTART,USER_GUIDE,ARCHITECTURE,BUILD,DEVELOPMENT,CHANGELOG,ICONS,UI_DESIGN,ROADMAP}.md` |
| 全量测试 | `scripts/run_full_tests.py`（`--mode local/gui-slow`） |
| 构建产物 | `scripts/build_installer.py` + `installer/doubi.nsi`（PyInstaller + NSIS） |
| 临时探针 | `.scratch/`（gitignore，不入版本） |

## 工具链

- **Python ≥ 3.10**（pyproject requires-python）
- **测试**：pytest + PySide6 offscreen（用 `QT_QPA_PLATFORM=offscreen`）
- **GUI**：PySide6 + qfluentwidgets（可选依赖；测试须对缺失环境容错，用 `pytest.importorskip` 守卫）
- **打包**：PyInstaller onedir + NSIS 3.x
- **lint**：ruff（`pyproject.toml` 配置；`--fix` 优先 + `--unsafe-fixes` 谨慎）

## 测试基线

**发版前必跑**（基线数字进 CHANGELOG / Release 正文）：

```powershell
# local：装齐 extras，排除会挂的 test_theme_apply_gui.py
python scripts/run_full_tests.py --mode local

# gui-slow：只跑 test_theme_apply_gui.py，仅当动过 ui/theme.py 时手工付代价
python scripts/run_full_tests.py --mode gui-slow
```

**已知全量跑会挂的边界**：

- `tests/test_theme_apply_gui.py`（28 例，`gui` + `slow`）→ local 模式默认排除
- ~~6 个跨文件 UI 测试合集跑会挂起~~ **0.3.11 已修**（2026-11）：根因是三条
  主题订阅/路由泄漏链把测试窗口钉死，qfluentwidgets `set_theme` 对累积注册
  控件二次方劣化（py-spy 定位）。修法见 CHANGELOG 0.3.11 §五——
  `theme.subscribe_theme` relay 重写 + `tests/conftest.py` 清墓 +
  shell regression 文件显式销毁窗口。037+039 同进程 >10min → 10.3s。
  若未来再出现「合集慢/挂」，先怀疑又有人裸 `connect(lambda:)` 到全局单例，
  用 py-spy dump 抓栈定位。
- ~~全量跑到 ~88% 卡死 / 比基线慢 12 倍~~ **0.5.1 已修**（2026-12）：根因是
  **测试进程里 qfluentwidgets 的控件注册表只进不出**——`StyleSheetManager.register()`
  挂的 `widget.destroyed` 注销回调要靠 C++ 析构才触发，而 `deleteLater()` 排的
  DeferredDelete 事件 `processEvents()` **不消费**（那是事件循环重新拿到控制权
  时才处理的阶段），于是测试建的窗口永远不销毁、注册表只涨不落
  （实测 0 → 3668 个控件），`set_theme()` 每次遍历整张表重刷 QSS → 二次方劣化，
  单个用例实测退化到 **361.7s**、进程 RSS 涨到 5.3 GB。
  修法：`tests/conftest.py` 的全局 autouse fixture 在每个用例后销毁残留顶层窗口
  并**显式补发 DeferredDelete**
  （`QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)`），
  注册表随即回落到 0；模块级共享窗口的模块用 `KEEP_TOP_LEVEL_WIDGETS = True`
  豁免（当前只有 `test_theme_apply_gui.py`）。
  修后全量 **18m52s → ~4m40s**、RSS 峰值（单跑实测）**363 MB**。
  `tests/test_ui_window_cleanup.py`（4 例）守着这条机制——其中
  `test_bbb_registry_is_cleaned_by_autouse_fixture` 守的是**接线**
  （把 conftest 里那行回收调用删掉它就会红，已做反向对照验证）。
  **若未来再出现「合集慢/挂」，第一件事是量注册表长度**：
  `len(qfluentwidgets.common.style_sheet.styleSheetManager.widgets)`
  ——它必须随用例回落到 0，不回落就说明又漏了窗口回收。

**测试里不许起真浏览器 / 真联网**：`tests/conftest.py` 的 `_block_real_network`
autouse fixture 在 socket 层拦截——连非回环地址当场抛 OSError（httpx 包成
ConnectError），把「静默真联网 → 慢慢挂死」变成「立刻失败」；回环放行，
本地起服务的用例不受影响。通用嗅探（Playwright）尤其危险：一旦在用例里真跑，
单用例 28.8s、网络被黑洞时直接挂死。`tests/test_mcp.py` 用替身 `Sniffer`
断掉那条路径（见 CHANGELOG 0.5.1 §九）。新增涉及嗅探的用例一律照抄那个替身。
`tests/test_no_real_network.py` 守着这个拦截器本身。

**断网口径探针**（防「测试静默真联网」）：`.scratch/nonet_hits.log`，
判据是 `^HIT` 行数（不是总行数——nonet.py v3 写 4 行/命中，v6 写 1 行/命中）。

## 发版固定动作

按顺序，不跳步：

1. **基线**：`--mode local` 全量测试，记录 passed/skipped 数字
2. **CHANGELOG 补段落**：用「症状 / 根因 / 修法 / 判据」四段式写；速查表加行；删速查表里的「暂未收录」提示
3. **打 tag**：`annotated`，单行 `X.Y.Z — <卖点>`，**不要**长 commit message 格式
4. **推远端**：`git push origin vX.Y.Z`（Gitee）+ `git push Github vX.Y.Z`（GitHub），两个都要显式推
5. **打包**：`python scripts/build_installer.py`（7-8 分钟）。
   0.3.14 起默认**最精简**：不捆绑 Chromium 内核（省约 430MB），保留
   playwright 客户端 + node 驱动（嗅探插件的运行时执行器与安装器）。
   通用嗅探降级为可选插件，用户在设置页「功能插件」一键安装（内核落
   `LOCALAPPDATA/ms-playwright`）。回退旧行为：`build_installer.py`
   透传 `--with-sniffer` 给 `build_exe.py`。构建后自动修剪 Qt 死重
   （Quick/Qml/Pdf/opengl32sw/96 国翻译，约 39MB）。
6. **SHA256 侧签** + **隔离静默验收**（NSIS /S，0.3.5 起不再卡在确认框，但仍要验）
7. **手工建 Release**：Gitee + GitHub 两个平台都要建

**`origin` = Gitee（主仓，含历史附件）**，`Github` = GitHub（镜像 + Release 分发）。

> **CI 已于 2026-11 整体移除**（`.github/workflows/` + Dependabot 已删）：
> 历史 5 次运行全部 failed、从未产出过安装包，发版一直全程手工。推 tag
> 不会触发任何自动动作；强推 / 重打标签后须手工核对 Release 资产哈希
> （见 `docs/BUILD.md` §8）。

## Commit 格式

```
<类型>(<范围>): <主题> — <卖点/根因>

* 改动 1
* 改动 2
* 测试 N 例通过

<文件 / 数字 / 链接>
```

- **类型**：`feat` / `fix` / `chore` / `docs` / `perf` / `refactor` / `test`
- **范围**：项目内的子模块名（`ui` / `core` / `server` / `cli` / `platforms` / `installer` / `tests` / `docs` / `changelog` / `release`）
- **不要栈式推送**：单版本走完整流程，不要发版中分批 commit + 中间 push
- **commit message 文件**：用 `.scratch/msg_*.txt` + `git commit -F`（PowerShell 5.1 对长 message 的 `→` 转义不稳）

## PowerShell 严格（必读）

**环境**：Windows 10/11 + PowerShell 5.1，`&&` / `||` 不可用，UTF-8 默认会带 BOM。

| 禁用 | 替代 |
| --- | --- |
| `&&` / `||` | `;` + `$LASTEXITCODE` 检查 |
| `tail` / `head` / `grep` / `wc` | `Select-Object -First/-Last` / `Select-String` / `Measure-Object` |
| `ls -la` | `Get-ChildItem \| Format-Table` |
| `python` 裸 | OK（PATH 里就是 python.exe），但 `npm` 用 `npm.cmd`，`npx` 用 `npx.cmd` |
| `python -m pip` 短选项 | 用长选项：`--find-links` 不写成 `-f` |
| `Remove-Item` 删除文件 | **硬拦截**——临时文件进工作树，`.gitignore` 排除，不删 |
| `mavis-trash` | 不可用（launcher 不可访问）——同上，进 `.scratch/` |
| `sed -i` | 用 Edit 工具（`edit`） |
| 写 UTF-8 文件 | `Set-Content -Encoding UTF8` 会写 BOM，改用 Write 工具 |
| bash 反斜杠转义 | 用 `$env:VAR='val'` + 单引号 |

**调试命令统一前缀**：`$env:PYTHONUNBUFFERED="1"; python -u ...` 避免管道缓冲假象。

## 编码与中文输出

- **日志乱码**：PowerShell 5.1 cp936 默认 + GBK 管道重编码
  → `PYTHONIOENCODING=utf-8` 或 `chcp 65001`
  → 关键脚本（`run_full_tests.py`）提示语已用英文
- **文件编码**：源码、文档统一 UTF-8 无 BOM（用 Write/Edit 工具，不走 PowerShell `Set-Content`）

## 一致性约定

- **bullet**：统一 `-`，不用 `*` / `+` / `1.`
- **每文件 1 个 H1**；H2/H3 不跳级
- **代码块加语言标签**（` ```python ` 而非 ` ``` `）
- **`from __future__ import annotations`**：annotation 永不求值，类型注解可以是字符串
- **typing.Dict/List/Tuple**：本仓 ≥ 3.10，**用内建** `dict` / `list` / `tuple`
- **`Optional[X]` / `Union[X, Y]`**：仍用 typing 导入（PEP 604 `X | None` 迁移待 P2 评估）

## 已知「静默失败」陷阱

工程实战中多次栽过的坑——给协作者提个醒：

- **qfluentwidgets `SegmentedWidget.currentItem()`** 返回 `SegmentedItem` 对象，**不是** routeKey 字符串
  → 取路由用 `currentRouteKey()`
- **qfluentwidgets `InfoBar.*(message=...)`** 第 2 个参数叫 `content`，无 `message`
  → 用 `title=` + `content=`
- **AST 守护测试** `tests/test_ui_qfluent_api_guards.py`：禁止 `currentItem()`、禁止 `InfoBar.* message=`、禁止未知 InfoBar 方法名
- **PySide6 offscreen 跨文件状态累积**：~~6 个 UI shell 测试合集跑会挂，单跑过
  → 发版前拆批跑~~ **已全修**（0.3.11 修主题订阅/路由泄漏链，0.5.1 再修
  qfluentwidgets 控件注册表只进不出那一层）→ 现在全量单进程直接跑即可，
  **不必拆批**。若又出现「合集慢/挂」，第一件事是量
  `len(qfluentwidgets.common.style_sheet.styleSheetManager.widgets)`
  ——它必须随用例回落到 0，不回落就说明又漏了窗口回收
- **测试会写用户真实 DB**：全量跑里 `Database` 默认连的是
  `~/.doubi/doubi.db`（不是 tmp），日志里能看到 `Database ready: ...` 那行。
  跑完一轮全量，用户库里会多出测试造的 task / media_item 记录。
  跑测试前先备份该文件；**不要**在用户有真实数据时反复跑全量。
  （本轮实测这不影响速度与稳定性，但它是「静默失败」——不报错、只是脏数据。）
- **断网探针** `.scratch/nonetSS.py` v6：每次命中写 1 行（v3 写 4 行/host=2 host）
  → 判据是 `^HIT` 行数，**不是文件总行数**
- **NSIS /S 静默安装**：0.3.5 起 `EnsureAppClosed` 在 `MessageBox` 之前 `IfSilent doubi_kill`，不必先 `Stop-Process doubi-gui`

## 跨项目偏好（user-level，非本项目独有）

- 质量优先于速度（每版本 typecheck 0 error + 全量测试全绿才发版）
- 真实使用驱动（上线后实测反馈 + 截图 = 下一版优先级）
- 决断力强（复杂方案不反复拉锯）
- 不喜欢栈式推送（commit + push 单版本走完）

---

*本文件随项目一起维护；改动后请同步 PR 描述。*
