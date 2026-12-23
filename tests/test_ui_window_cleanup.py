"""全局窗口回收的回归守护。

0.5.1 之前，全量单进程回归跑到 ~88% 就「卡住」——根因不在业务代码，而在
测试进程里 qfluentwidgets 的控件注册表**只进不出**：

- ``StyleSheetManager.register()`` 给每个被库设过样式表的控件挂一条
  ``widget.destroyed.connect(lambda: self.deregister(widget))``；
- 测试建的窗口永远不被 C++ 销毁——``QWidget.deleteLater()`` 只是往队列里
  排一个 DeferredDelete 事件，而 ``QApplication.processEvents()`` **不消费**
  DeferredDelete（那是事件循环重新拿到控制权时才处理的阶段）；
- 于是 ``destroyed`` 永远不发，注册表条目永远不摘；
- ``DouBi.ui.theme.set_theme()`` 每次切主题都遍历整张表、逐个重刷 QSS
  （实测 ~9ms/控件），表越滚越大 → **二次方劣化**。

实测（修复前，单进程全量跑）：注册表从 0 涨到 3668 个控件，
``test_ui_polish.py::test_load_app_icon_follows_current_theme``
单个用例 **361.7 秒**；进程 RSS 一路涨到 5 GB 量级。

修法是每个用例跑完显式补发 DeferredDelete（见 ``tests/conftest.py``）。
本文件把那条机制钉死，避免以后有人把补发那行删掉、或新写的测试文件
又漏掉回收——回归的表现不是「某个用例红了」，而是「整轮跑到 88% 又开始卡」。

**对象选择很关键**：必须用 DouBi 自己的 ``MainWindow``，不能用裸
``FluentWidget``。``MainWindow`` 被「信号 → bound method」的连接钉住，
Python GC 看穿不了它的引用环，所以它**不会**被自动回收——这正是泄漏链的
起点；裸 ``FluentWidget`` 没有这层钉子，GC 一收就走，压根测不到东西。
"""

from __future__ import annotations

import gc
import os
import sys
from pathlib import Path

# Force Qt to render off-screen so the test never needs a display.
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

    app = QApplication.instance() or QApplication(sys.argv)
    yield app


@pytest.fixture(scope="module")
def registry_baseline():
    """模块起始时的注册表大小——「回落」的参照点。

    必须在**任何**窗口被建出来之前取值，所以由第一条用例触发创建。
    """
    from qfluentwidgets.common.style_sheet import styleSheetManager

    return len(styleSheetManager.widgets)


def _make_main_window():
    """建一个 DouBi 主窗口——真正会被钉住、因而真正泄漏的那个对象。"""
    from doubi.ui.main_window import build_main_window

    return build_main_window()()


def _registry_size() -> int:
    from qfluentwidgets.common.style_sheet import styleSheetManager

    return len(styleSheetManager.widgets)


@pytest.fixture(scope="module")
def leak_premise(qapp, registry_baseline):
    """确认泄漏链仍然成立：``MainWindow`` 建出来后**不会**被 Python GC 回收。

    如果哪天上游（qfluentwidgets / PySide6）把「信号 → bound method」那条
    连接改掉了，窗口就能被自动回收——那意味着「整轮跑到 88% 卡死」的根因
    已经不存在，本文件的守护用例也就没有意义了。这时**整份文件跳过**，
    而不是让它们假红。
    """
    from tests.conftest import _destroy_top_level_widgets

    win = _make_main_window()
    win.show()
    qapp.processEvents()
    before = _registry_size()
    del win
    qapp.processEvents()
    gc.collect()

    if _registry_size() < before:
        pytest.skip(
            "MainWindow 现在会被 GC 自动回收——泄漏链的前提已经变了，"
            "tests/test_ui_window_cleanup.py 的守护用例需要重新设计",
        )

    # 探测用的窗口自己也会泄漏，显式回收掉，别污染后面的基线。
    _destroy_top_level_widgets()
    return True


def test_destroy_top_level_widgets_shrinks_style_sheet_registry(
    qapp, registry_baseline, leak_premise
):
    """补发 DeferredDelete 之后，qfluentwidgets 的注册表必须回落。

    这是「全量跑到 88% 卡死」那条二次方劣化的直接判据：注册表只进不出时，
    ``set_theme()`` 的耗时会随用例序号线性增长。
    """
    from tests.conftest import _destroy_top_level_widgets

    win = _make_main_window()
    win.show()
    qapp.processEvents()
    assert _registry_size() > registry_baseline, (
        "前置条件没成立：窗口的控件没进注册表，本用例测不到东西"
    )

    _destroy_top_level_widgets()

    assert _registry_size() == registry_baseline, (
        "补发 DeferredDelete 之后注册表没有回落——"
        "全量回归会重新退化到「跑到 88% 就卡死」的二次方劣化"
    )


def test_window_cleanup_keeps_registry_flat_across_repeated_windows(
    qapp, registry_baseline, leak_premise
):
    """连建 N 个窗口再回收，注册表必须回到基线，而不是线性堆积。

    这一条守的是「累积」而不是「单次」：修复前每建一个窗口就多 200+ 个
    条目永不摘掉，跑完整轮就是 3600+ 个。
    """
    from tests.conftest import _destroy_top_level_widgets

    for _ in range(3):
        win = _make_main_window()
        win.show()
        qapp.processEvents()
        _destroy_top_level_widgets()

    assert _registry_size() == registry_baseline, (
        f"连建 3 个窗口后注册表是 {_registry_size()}，"
        f"基线 {registry_baseline}——控件在累积"
    )


# ---------------------------------------------------------------------------
# 下面两条守的是**接线**，不是机制
# ---------------------------------------------------------------------------
#
# 前面的用例直接调 ``_destroy_top_level_widgets()`` 验证机制本身；但如果有人
# 把 conftest 的 autouse fixture 里那行调用删掉，前面的用例照样绿——只有
# 下面这两条会红。所以两条都要有。


def test_aaa_leaves_a_window_behind(qapp, registry_baseline, leak_premise):
    """故意留一个窗口不回收，交给下一条用例检验 autouse fixture。

    名字里的 ``aaa`` 是为了保证它跑在 ``bbb`` 前面（pytest 按定义顺序执行）。
    """
    win = _make_main_window()
    win.show()
    qapp.processEvents()

    assert _registry_size() > registry_baseline, (
        "前置条件没成立：窗口的控件没进注册表"
    )


def test_bbb_registry_is_cleaned_by_autouse_fixture(qapp, registry_baseline, leak_premise):
    """上一条用例留下的窗口必须已被 autouse fixture 回收。

    这条守住的是**接线**：把 ``tests/conftest.py`` 里
    ``_destroy_top_level_widgets()`` 那行删掉，这里就会红
    （已做反向对照验证：摘掉那行，本用例报「注册表 213 ≠ 基线 0」）。
    """
    assert _registry_size() == registry_baseline, (
        f"上一条用例留下的窗口没有被 autouse fixture 回收"
        f"（注册表 {_registry_size()} ≠ 基线 {registry_baseline}）"
        f"——conftest 里的窗口回收接线断了"
    )
