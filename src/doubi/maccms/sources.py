"""MacCMS 内容源管理 — 持久化 + 内置源种子 + 失败熔断 + 结果缓存。

源清单落盘在 ``~/.doubi/maccms_sources.json``（与 config.yml 分开——
源是「数据」不是「偏好」，设置页的启停/检测即时写盘，不走 AppConfig
的保存链路）。首次访问且清单不存在时，自动写入 BeyondTV 迁移的
20 个内置采集站（与 BeyondTV ``server/lib/sources.js`` 的
``ensureLegacySources`` 同语义）。

熔断：连续 ``CIRCUIT_THRESHOLD`` 次失败的源临时跳过
``CIRCUIT_COOLDOWN`` 秒，避免每次搜索都被最慢的死源拖住。
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .catalog import VodItem, clean_text

logger = logging.getLogger("doubi.maccms.sources")

DEFAULT_DETAIL_PATH = "/index.php/vod/detail/id/{id}.html"

#: 聚合搜索单源超时（秒）。与 BeyondTV 一致：8s 搜索 / 10s 详情。
SEARCH_TIMEOUT = 8.0
DETAIL_TIMEOUT = 10.0
SEARCH_RESULT_CAP = 120
SEARCH_CACHE_TTL = 5 * 60
SEARCH_CACHE_LIMIT = 100
DETAIL_CACHE_LIMIT = 500
CIRCUIT_THRESHOLD = 3
CIRCUIT_COOLDOWN = 5 * 60

#: 请求头——采集站普遍按浏览器 UA 风控，Chrome 122 的 UA 与 BeyondTV
#: 迁移清单保持一致。
LEGACY_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

DOUBAN_HEADERS: dict[str, str] = {
    "User-Agent": LEGACY_HEADERS["User-Agent"],
    "Referer": "https://movie.douban.com/",
}

DOUBAN_BASE = "https://movie.douban.com"

#: BeyondTV 从 LibreTV-TauriApp 1.0 静态迁移的 20 个内置采集站。
#: 仅协议与地址；不含内容，不含任何授权绕过逻辑。
BUILTIN_SOURCES: list[dict[str, str]] = [
    {"code": "dyttzy", "name": "电影天堂资源", "url": "http://caiji.dyttzyapi.com/api.php/provide/vod/", "detail_base": "http://caiji.dyttzyapi.com", "detail_mode": "html"},
    {"code": "ruyi", "name": "如意资源", "url": "https://cj.rycjapi.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "bfzy", "name": "暴风资源", "url": "https://bfzyapi.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "tyyszy", "name": "天涯资源", "url": "https://tyyszy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "xiaomaomi", "name": "小猫咪资源", "url": "https://zy.xiaomaomi.cc/api.php/provide/vod/", "detail_base": "https://zy.xiaomaomi.cc", "detail_mode": "html"},
    {"code": "ffzy", "name": "非凡影视", "url": "http://ffzy5.tv/api.php/provide/vod/", "detail_base": "http://ffzy5.tv", "detail_mode": "html"},
    {"code": "heimuer", "name": "黑木耳", "url": "https://json.heimuer.xyz/api.php/provide/vod/", "detail_base": "https://heimuer.tv", "detail_mode": "html"},
    {"code": "zy360", "name": "360资源", "url": "https://360zy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "wolong", "name": "卧龙资源", "url": "https://wolongzyw.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "hwba", "name": "华为吧资源", "url": "https://cjhwba.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "jisu", "name": "极速资源", "url": "https://jszyapi.com/api.php/provide/vod/", "detail_base": "https://jszyapi.com", "detail_mode": "html"},
    {"code": "dbzy", "name": "豆瓣资源", "url": "https://dbzy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "mozhua", "name": "魔爪资源", "url": "https://mozhuazy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "mdzy", "name": "魔都资源", "url": "https://www.mdzyapi.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "zuid", "name": "最大资源", "url": "https://api.zuidapi.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "yinghua", "name": "樱花资源", "url": "https://m3u8.apiyhzy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "baidu", "name": "百度云资源", "url": "https://api.apibdzy.com/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "wujin", "name": "无尽资源", "url": "https://api.wujinapi.me/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "wwzy", "name": "旺旺短剧", "url": "https://wwzy.tv/api.php/provide/vod/", "detail_mode": "json"},
    {"code": "ikun", "name": "iKun资源", "url": "https://ikunzyapi.com/api.php/provide/vod/", "detail_mode": "json"},
]


@dataclass
class MaccmsSource:
    """一个 MacCMS 采集站配置。"""

    id: str
    url: str
    name: str = "未命名源"
    code: str = ""
    detail_base: str = ""
    detail_path: str = DEFAULT_DETAIL_PATH
    detail_mode: str = "json"            # "json" | "html"
    enabled: bool = True
    builtin: bool = False
    note: str = ""
    status: str = "未检测"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id, "code": self.code, "name": self.name,
            "url": self.url, "detail_base": self.detail_base,
            "detail_path": self.detail_path, "detail_mode": self.detail_mode,
            "enabled": self.enabled, "builtin": self.builtin,
            "note": self.note, "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> MaccmsSource:
        return cls(
            id=str(data.get("id") or ""),
            url=str(data.get("url") or ""),
            name=clean_text(data.get("name"), 40) or "未命名源",
            code=clean_text(data.get("code"), 40),
            detail_base=str(data.get("detail_base") or ""),
            detail_path=str(data.get("detail_path") or DEFAULT_DETAIL_PATH),
            detail_mode="html" if data.get("detail_mode") == "html" else "json",
            enabled=data.get("enabled") is not False,
            builtin=bool(data.get("builtin")),
            note=clean_text(data.get("note"), 80),
            status=clean_text(data.get("status"), 120) or "未检测",
        )


def source_id(url: str) -> str:
    """按 URL 派生稳定 id（与 BeyondTV 的 base64url 同构）。"""
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")[:24]


def build_url(base: str, params: dict[str, str]) -> str:
    """在 base 上追加/覆盖查询参数（qs 顺序不保证，仅协议拼接）。"""
    parts = urlsplit(base)
    query = parse_qs(parts.query, keep_blank_values=True)
    for key, value in params.items():
        query[key] = [value]
    encoded = urlencode([(k, v) for k, vs in query.items() for v in vs])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, encoded, parts.fragment))


def allowed_url(url: str) -> bool:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


class SourceStore:
    """线程安全的内容源仓库：内存 Map + JSON 落盘 + 熔断 + 缓存。"""

    def __init__(self, path: Path, *, home: Optional[Path] = None) -> None:
        self._path = Path(path)
        self._home = home
        self._lock = threading.RLock()
        self._sources: dict[str, MaccmsSource] = {}
        self._failures: dict[str, dict[str, float]] = {}
        self._search_cache: dict[str, tuple[float, object]] = {}
        self._detail_cache: dict[str, VodItem] = {}
        self._load()

    # ---- 持久化 -------------------------------------------------------

    def _load(self) -> None:
        """读盘；清单不存在时写入内置源种子。全部防御式——坏 JSON
        不能让应用起不来。"""
        data: list[dict[str, object]] = []
        try:
            if self._path.is_file():
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    data = [d for d in loaded if isinstance(d, dict)]
        except (OSError, json.JSONDecodeError):
            logger.warning("maccms 源清单读取失败: %s", self._path, exc_info=True)

        for d in data:
            src = MaccmsSource.from_dict(d)
            if src.id and allowed_url(src.url):
                self._sources[src.id] = src

        if not self._sources:
            self._seed_builtin()

    def _seed_builtin(self) -> None:
        for item in BUILTIN_SOURCES:
            sid = source_id(item["url"])
            self._sources[sid] = MaccmsSource(
                id=sid,
                url=item["url"],
                name=item["name"],
                code=item.get("code", ""),
                detail_base=item.get("detail_base", ""),
                detail_mode=item.get("detail_mode", "json"),
                enabled=True,
                builtin=True,
            )
        self.persist()

    def persist(self) -> bool:
        """写盘。返回是否成功；失败只记日志（设置页会显示上一次
        检测状态，丢了启停状态不算致命）。"""
        with self._lock:
            payload = [s.to_dict() for s in self._sources.values()]
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return True
        except OSError:
            logger.error("maccms 源清单写盘失败: %s", self._path, exc_info=True)
            return False

    # ---- CRUD ---------------------------------------------------------

    def all_sources(self) -> list[MaccmsSource]:
        with self._lock:
            return list(self._sources.values())

    def get(self, sid: str) -> Optional[MaccmsSource]:
        with self._lock:
            return self._sources.get(sid)

    def upsert(self, source: MaccmsSource) -> None:
        with self._lock:
            self._sources[source.id] = source
        self.persist()

    def remove(self, sid: str) -> bool:
        with self._lock:
            existed = self._sources.pop(sid, None) is not None
        if existed:
            self.persist()
        return existed

    def set_enabled(self, sid: str, enabled: bool) -> None:
        with self._lock:
            src = self._sources.get(sid)
            if src is None:
                return
            src.enabled = enabled
        self.persist()
        if enabled:
            src = self.get(sid)
            if src is not None:
                self.clear_failures([src.name])

    def set_all_enabled(self, enabled: bool, *, builtin_only: bool = False) -> int:
        count = 0
        with self._lock:
            for src in self._sources.values():
                if builtin_only and not src.builtin:
                    continue
                src.enabled = enabled
                count += 1
        self.persist()
        if enabled:
            self.clear_failures()
        return count

    # ---- 熔断 ---------------------------------------------------------

    def _circuit_entry(self, name: str) -> Optional[dict[str, float]]:
        return self._failures.get(clean_text(name, 40))

    def is_circuit_open(self, name: str) -> bool:
        entry = self._circuit_entry(name)
        if not entry:
            return False
        until = entry.get("until", 0.0)
        if until <= time.monotonic():
            self._failures.pop(clean_text(name, 40), None)
            return False
        return True

    def record_failure(self, name: str) -> None:
        key = clean_text(name, 40)
        if not key:
            return
        with self._lock:
            entry = self._failures.setdefault(key, {"count": 0.0, "until": 0.0})
            entry["count"] += 1
            if entry["count"] >= CIRCUIT_THRESHOLD:
                entry["until"] = time.monotonic() + CIRCUIT_COOLDOWN

    def record_success(self, name: str) -> None:
        self._failures.pop(clean_text(name, 40), None)

    def clear_failures(self, names: Optional[list[str]] = None) -> None:
        with self._lock:
            if names is None:
                self._failures.clear()
                return
            for name in names:
                self._failures.pop(clean_text(name, 40), None)

    def enabled_sources(self) -> list[MaccmsSource]:
        with self._lock:
            return [
                s for s in self._sources.values()
                if s.enabled and not self.is_circuit_open(s.name)
            ]

    def skipped_sources(self) -> list[MaccmsSource]:
        with self._lock:
            return [
                s for s in self._sources.values()
                if s.enabled and self.is_circuit_open(s.name)
            ]

    # ---- 缓存 ---------------------------------------------------------

    def get_cached(self, key: str) -> Optional[object]:
        with self._lock:
            item = self._search_cache.get(key)
        if not item:
            return None
        expires, data = item
        if expires <= time.monotonic():
            with self._lock:
                self._search_cache.pop(key, None)
            return None
        return data

    def set_cached(self, key: str, data: object) -> None:
        with self._lock:
            if len(self._search_cache) >= SEARCH_CACHE_LIMIT:
                self._search_cache.pop(next(iter(self._search_cache)))
            self._search_cache[key] = (time.monotonic() + SEARCH_CACHE_TTL, data)

    def clear_cache(self) -> None:
        with self._lock:
            self._search_cache.clear()

    def cache_detail(self, movie: VodItem) -> None:
        with self._lock:
            if len(self._detail_cache) >= DETAIL_CACHE_LIMIT:
                self._detail_cache.pop(next(iter(self._detail_cache)))
            self._detail_cache[movie.id] = movie

    def get_detail(self, vid: str) -> Optional[VodItem]:
        with self._lock:
            return self._detail_cache.get(vid)

    def find_detail_by_raw_id(self, raw_id: str) -> Optional[VodItem]:
        """按源的原始 vod_id 反查缓存的详情（id 只在源内唯一，
        所以命中前必须确认 source 一致——这里返回第一条同 id 的
        缓存即可，调用方（adapter）只用于把 URL 映射回 vod 键）。"""
        with self._lock:
            for movie in self._detail_cache.values():
                if movie.id.split(":")[-1] == str(raw_id):
                    return movie
        return None


#: 进程级默认仓库。懒创建——首次调用 :func:`default_store` 才碰磁盘。
_default_store: Optional[SourceStore] = None
_default_lock = threading.Lock()


def default_store_path(home: Optional[Path] = None) -> Path:
    from ..core.storage.paths import data_home

    return data_home(home) / "maccms_sources.json"


def default_store(home: Optional[Path] = None) -> SourceStore:
    """进程级单例仓库（测试传 ``home`` 隔离时请直接构造 :class:`SourceStore`）。"""
    global _default_store
    if _default_store is None:
        with _default_lock:
            if _default_store is None:
                _default_store = SourceStore(default_store_path(home))
    return _default_store


__all__ = [
    "MaccmsSource",
    "SourceStore",
    "source_id",
    "build_url",
    "allowed_url",
    "default_store",
    "default_store_path",
    "BUILTIN_SOURCES",
    "DEFAULT_DETAIL_PATH",
    "LEGACY_HEADERS",
    "DOUBAN_HEADERS",
    "DOUBAN_BASE",
    "SEARCH_TIMEOUT",
    "DETAIL_TIMEOUT",
    "SEARCH_RESULT_CAP",
]
