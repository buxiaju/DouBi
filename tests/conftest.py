"""全测试共享的 autouse fixture。

这里有三件「每个测试跑完必须做」的清理 / 兜底，缺一件都会让全量回归退化到
像卡死。前两件在下面，第三件（禁止真联网）在文件下半段。

**一、qrouter 清墓（2026-11）**

qfluentwidgets 的全局 Router（``qrouter``）用普通 dict 强引用每个导航过的
QStackedWidget，且**没有任何注销 API**。每个测试建一个主窗、从不关闭，
不清理的话 qrouter 把几百个窗口连同整棵控件树钉到进程结束。
theme.subscribe_theme 的两条泄漏链（_callbacks 强引用 + qconfig 裸 lambda
连接）已在产品侧修掉，此处是 qfluentwidgets 内部全局表的兜底。

**二、顶层窗口显式销毁 + 补发 DeferredDelete（2026-12）**

这一条是「全量回归跑到 88% 之后单用例退化到几百秒」的真正根因，和
qrouter 是**不同的**一条链：qfluentwidgets 的 ``StyleSheetManager`` 维护
一个 ``styleSheetManager.widgets`` 注册表，每个被库设过样式表的控件都在里面；
``DouBi.ui.theme.set_theme()`` 每次切主题都遍历这张表、把每个控件的 QSS
重刷一遍（实测 ~9ms/控件）。控件只进不出 → 表越滚越大 → 切主题越慢，
且是二次方。

控件为什么只进不出？``StyleSheetManager.register()`` 里有一句
``widget.destroyed.connect(lambda: self.deregister(widget))``——这条 lambda
强引用 widget 自己，形成引用环；更关键的是，测试里没人真的销毁窗口：
``QWidget.deleteLater()`` 只是往队列里排一个 DeferredDelete 事件，而
``QApplication.processEvents()`` **不消费** DeferredDelete（那是事件循环
重新拿到控制权时才处理的阶段）。于是 C++ 窗口永远不销毁 → ``destroyed``
信号永远不发 → 注册表条目永远不摘。

实测（0.5.1 修复前，单进程全量跑）：
  - 注册表从 0 涨到 3668 个控件；
  - ``test_ui_polish.py::test_load_app_icon_follows_current_theme``
    单个用例 **361.7 秒**；``test_header_qss_uses_gradient_or_fallback``
    57.7 秒——这就是「跑到 88% 就卡住」的真相；
  - 进程 RSS 一路涨到 5.3 GB。

修法：每个用例跑完，把残留的顶层窗口 ``deleteLater()``，然后**显式补发**
DeferredDelete 事件（``QCoreApplication.sendPostedEvents(None,
QEvent.Type.DeferredDelete)``）。C++ 层销毁会触发 ``destroyed``，
qfluentwidgets 的注销回调照常执行，注册表随之变短。修完注册表在用例之间
回落到 0，切主题的耗时不再随用例序号增长。

两个模块级例外：``tests/test_theme_apply_gui.py`` 的 ``window`` fixture 是
module 级的、多个参数化用例共用同一个窗口，不能在用例之间销毁——该模块用
``KEEP_TOP_LEVEL_WIDGETS = True`` 声明豁免。
"""
import gc

import pytest


def _purge_qrouter() -> None:
    """清空 qfluentwidgets 全局 Router 的强引用表。"""
    try:
        from qfluentwidgets.common.router import qrouter
    except ImportError:  # pragma: no cover - 无 GUI 环境
        return
    qrouter.stackHistories.clear()
    qrouter.history.clear()


def _destroy_top_level_widgets() -> None:
    """销毁残留的顶层窗口，并补发 DeferredDelete 让 C++ 层真正析构。

    只处理 ``parent() is None`` 的顶层窗口：子控件由父窗口带着一起销毁，
    而 module 级 fixture 持有的 QApplication 不是 QWidget，不在其列。
    """
    try:
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication, QWidget
    except ImportError:  # pragma: no cover - 无 GUI 环境
        return

    if QApplication.instance() is None:
        return

    for widget in list(QApplication.topLevelWidgets()):
        if not isinstance(widget, QWidget) or widget.parent() is not None:
            continue
        try:
            widget.deleteLater()
        except RuntimeError:  # pragma: no cover - 已被销毁
            continue

    # 关键：processEvents 不消费 DeferredDelete，必须显式补发。
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture(autouse=True)
def _purge_qrouter_and_gc(request):
    yield
    _purge_qrouter()
    if not getattr(request.module, "KEEP_TOP_LEVEL_WIDGETS", False):
        _destroy_top_level_widgets()
    gc.collect()


# ---------------------------------------------------------------------------
# 禁止测试进程连真实外网（只放行回环）
# ---------------------------------------------------------------------------
#
# 0.3.3 就宣称「全量测试零真实网络访问」，但一直缺少兜底机制——0.5.1 就抓到
# 一个用例真起 Playwright 浏览器访问 example.com（单用例 28.8s，网络被黑洞
# 时直接挂死）。静默真联网的用例不会「红」，只会「慢」和「挂」，很难被发现。
#
# 这里在 socket 层兜底：连非回环地址当场抛 OSError（httpx 会包成
# ConnectError，用例里「网络失败」那一侧的断言仍然成立），把「慢慢挂死」
# 变成「立刻失败」。

_ALLOWED_NET_HOSTS = {"", "localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _is_loopback_host(host) -> bool:
    """判断主机名 / IP 是否属于回环。None / 空串视为本机。"""
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    host = str(host).strip()
    if not host:
        return True
    if host.lower() in _ALLOWED_NET_HOSTS:
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _block_real_network(request):
    """拦截测试进程里一切指向真实外网的连接。

    确实需要联网的模块可以声明 ``ALLOW_REAL_NETWORK = True`` 豁免——
    但那种模块等于把「测试会不会挂死」这件事又交回给网络，必须写清楚理由。
    """
    import socket

    if getattr(request.module, "ALLOW_REAL_NETWORK", False):
        yield
        return

    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_loopback_host(host):
            raise OSError(
                f"测试禁止真实网络访问：{host!r}（只放行回环地址）"
            )
        return real_getaddrinfo(host, port, *args, **kwargs)

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(address, (tuple, list)) and not _is_loopback_host(host):
            raise OSError(
                f"测试禁止真实网络访问：{host!r}（只放行回环地址）"
            )
        return real_connect(self, address)

    def _guarded_connect_ex(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(address, (tuple, list)) and not _is_loopback_host(host):
            raise OSError(
                f"测试禁止真实网络访问：{host!r}（只放行回环地址）"
            )
        return real_connect_ex(self, address)

    socket.getaddrinfo = _guarded_getaddrinfo
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    try:
        yield
    finally:
        socket.getaddrinfo = real_getaddrinfo
        socket.socket.connect = real_connect
        socket.socket.connect_ex = real_connect_ex
