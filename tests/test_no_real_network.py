"""测试进程禁止连真实外网——回归守护。

0.3.3 就宣称「全量测试零真实网络访问」，但一直缺少兜底机制：静默真联网的
用例不会「红」，只会「慢」和「挂」，很难被发现。0.5.1 就抓到过一个——某个用例
在 yt-dlp 失败后兜底到通用嗅探，**真起了 Playwright 浏览器**访问 example.com
（单用例 28.8s，网络被黑洞时直接挂死）。

``tests/conftest.py`` 的 ``_block_real_network`` autouse fixture 在 socket 层
拦截：连非回环地址当场抛 OSError，把「慢慢挂死」变成「立刻失败」。
本文件守住这个拦截器本身——它一旦被摘掉，测试就会重新开始真联网。
"""

from __future__ import annotations

import socket

import pytest


def test_real_network_is_blocked():
    """解析一个真实外网域名必须被拦下，而不是真的发 DNS 请求。"""
    with pytest.raises(OSError, match="测试禁止真实网络访问"):
        socket.getaddrinfo("example.com", 80)


def test_loopback_is_not_blocked():
    """回环地址放行——本地起服务的用例（REST / MCP / DB）不能被误伤。"""
    try:
        socket.getaddrinfo("127.0.0.1", 80)
    except OSError as exc:
        # 连接被拒是正常的（没人在 80 端口听），但不能是「禁止真实网络访问」。
        assert "测试禁止真实网络访问" not in str(exc), (
            f"回环地址被误拦：{exc}"
        )


def test_localhost_name_is_allowed():
    """``localhost`` 这个名字同样放行。"""
    try:
        socket.getaddrinfo("localhost", 80)
    except OSError as exc:
        assert "测试禁止真实网络访问" not in str(exc), (
            f"localhost 被误拦：{exc}"
        )
