"""doubi.maccms.sources 测试 — 源仓库 / 内置种子 / 熔断 / 缓存。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from doubi.maccms.sources import (
    BUILTIN_SOURCES,
    MaccmsSource,
    SourceStore,
    allowed_url,
    build_url,
    source_id,
)


@pytest.fixture()
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "maccms_sources.json"


class TestSeeding:
    def test_first_run_seeds_20_builtin_sources(self, store_path):
        store = SourceStore(store_path)
        sources = store.all_sources()
        assert len(sources) == len(BUILTIN_SOURCES) == 20
        assert all(s.builtin for s in sources)
        assert all(s.enabled for s in sources)
        # 清单已落盘，二次构造不再重复种子
        store2 = SourceStore(store_path)
        assert len(store2.all_sources()) == 20

    def test_existing_file_respected(self, store_path):
        custom = MaccmsSource(id=source_id("https://my.example/vod/"),
                              url="https://my.example/vod/", name="我的源",
                              enabled=False)
        store_path.write_text(json.dumps([custom.to_dict()], ensure_ascii=False),
                              encoding="utf-8")
        store = SourceStore(store_path)
        assert len(store.all_sources()) == 1
        assert store.all_sources()[0].name == "我的源"
        assert store.all_sources()[0].enabled is False

    def test_broken_json_falls_back_to_seed(self, store_path):
        store_path.write_text("{oops", encoding="utf-8")
        store = SourceStore(store_path)
        assert len(store.all_sources()) == 20


class TestCrud:
    def test_toggle_persists(self, store_path):
        store = SourceStore(store_path)
        first = store.all_sources()[0]
        store.set_enabled(first.id, False)
        store2 = SourceStore(store_path)
        assert store2.get(first.id).enabled is False

    def test_set_all_enabled(self, store_path):
        store = SourceStore(store_path)
        assert store.set_all_enabled(False) == 20
        assert store.enabled_sources() == []
        assert store.set_all_enabled(True) == 20
        assert len(store.enabled_sources()) == 20

    def test_upsert_and_remove_custom(self, store_path):
        store = SourceStore(store_path)
        sid = source_id("https://add.example/vod/")
        store.upsert(MaccmsSource(id=sid, url="https://add.example/vod/",
                                  name="新增", builtin=False))
        assert store.get(sid).name == "新增"
        assert store.remove(sid) is True
        assert store.get(sid) is None


class TestCircuit:
    def test_opens_after_threshold_and_recovers(self, store_path):
        store = SourceStore(store_path)
        for _ in range(3):
            store.record_failure("死源")
        assert store.is_circuit_open("死源") is True
        names = {s.name for s in store.enabled_sources()}
        assert "死源" not in names
        # 成功即重置
        store.record_success("死源")
        assert store.is_circuit_open("死源") is False

    def test_skipped_sources_reports_circuit_open(self, store_path):
        store = SourceStore(store_path)
        first = store.all_sources()[0]
        for _ in range(3):
            store.record_failure(first.name)
        assert [s.id for s in store.skipped_sources()] == [first.id]


class TestCache:
    def test_search_cache_ttl_expiry(self, store_path, monkeypatch):
        store = SourceStore(store_path)
        store.set_cached("k", {"v": 1})
        assert store.get_cached("k") == {"v": 1}
        # 把时间推到过期之后
        import doubi.maccms.sources as src_mod

        real_mono = src_mod.time.monotonic
        monkeypatch.setattr(src_mod.time, "monotonic",
                            lambda: real_mono() + 10 * 60)
        assert store.get_cached("k") is None

    def test_cache_limit_evicts_oldest(self, store_path):
        store = SourceStore(store_path)
        for i in range(150):
            store.set_cached(f"k{i}", i)
        assert store.get_cached("k0") is None
        assert store.get_cached("k149") == 149

    def test_detail_cache_roundtrip(self, store_path):
        from doubi.maccms.catalog import normalize_vod

        store = SourceStore(store_path)
        movie = normalize_vod({"vod_id": 1, "vod_name": "x"}, "源")
        store.cache_detail(movie)
        assert store.get_detail(movie.id) is movie
        assert store.find_detail_by_raw_id("1") is movie


class TestUrlHelpers:
    def test_build_url_appends_params(self):
        assert build_url("http://a.com/api.php/provide/vod/?ac=videolist",
                         {"wd": "测试"}) == \
            "http://a.com/api.php/provide/vod/?ac=videolist&wd=%E6%B5%8B%E8%AF%95"

    def test_build_url_overrides_existing(self):
        assert "ids=42" in build_url("http://a.com/api.php/provide/vod/?ac=videolist&ids=1",
                                     {"ids": "42"})

    def test_allowed_url_rejects_non_http(self):
        assert allowed_url("https://ok.com/vod/") is True
        assert allowed_url("ftp://bad.com") is False
        assert allowed_url("javascript:alert(1)") is False
        assert allowed_url("not a url") is False
