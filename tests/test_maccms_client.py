"""doubi.maccms.client 测试 — 聚合搜索 / 详情 / 分享页解析（mock HTTP）。

所有网络层都被 monkeypatch（``_fetch_text`` / ``fetch_json``），不真出网。
"""

from __future__ import annotations

import json

import pytest

from doubi.maccms import client as mc
from doubi.maccms.sources import SourceStore, source_id


def make_store(tmp_path, extra_sources=()):
    store = SourceStore(tmp_path / "s.json")
    for s in extra_sources:
        store.upsert(s)
    return store


def json_body(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_search_source_parses_and_attaches_meta(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    src = store.enabled_sources()[0]

    async def fake_fetch(url, **kw):
        return {"list": [
            {"vod_id": 1, "vod_name": "片子", "vod_score": "7.5"},
        ]}

    monkeypatch.setattr(mc, "fetch_json", fake_fetch)
    movies = await mc.search_source(src, "片子")
    assert len(movies) == 1
    m = movies[0]
    assert m.source == src.name
    assert m.source_id == src.id
    assert m.detail_mode == src.detail_mode


@pytest.mark.asyncio
async def test_search_all_isolates_failed_source(tmp_path, monkeypatch):
    from doubi.maccms.sources import MaccmsSource

    store = make_store(tmp_path)
    # 全部内置源停用，只启用一个 host 可控的假源 + 一个必炸的假源
    for s in store.all_sources():
        store.set_enabled(s.id, False)
    good = MaccmsSource(id=source_id("https://good-host.example/vod/"),
                        url="https://good-host.example/api.php/provide/vod/",
                        name="好源")
    bad = MaccmsSource(id=source_id("https://bad-host.example/vod/"),
                       url="https://bad-host.example/api.php/provide/vod/",
                       name="坏源")
    store.upsert(good)
    store.upsert(bad)

    async def fake_fetch(url, **kw):
        if "good-host" in url:
            return {"list": [{"vod_id": 1, "vod_name": "命中"}]}
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(mc, "fetch_json", fake_fetch)
    payload = await mc.search_all("命中", store=store)
    assert [m.title for m in payload["results"]] == ["命中"]
    assert payload["results"][0].source == "好源"
    assert any("坏源" in e for e in payload["errors"])
    assert payload["searched"] == 2


@pytest.mark.asyncio
async def test_search_all_caches(tmp_path, monkeypatch):
    from doubi.maccms.sources import MaccmsSource

    store = make_store(tmp_path)
    for s in store.all_sources():
        store.set_enabled(s.id, False)
    store.upsert(MaccmsSource(id=source_id("https://cache-host.example/vod/"),
                              url="https://cache-host.example/api.php/provide/vod/",
                              name="缓存源"))

    n = {"c": 0}

    async def fake_fetch(url, **kw):
        n["c"] += 1
        return {"list": [{"vod_id": 1, "vod_name": "缓存片"}]}

    monkeypatch.setattr(mc, "fetch_json", fake_fetch)
    first = await mc.search_all("缓存片", store=store)
    second = await mc.search_all("缓存片", store=store)
    assert n["c"] == 1
    assert second.get("cached") is True
    assert [m.title for m in second["results"]] == [m.title for m in first["results"]]


@pytest.mark.asyncio
async def test_fetch_detail_json_first_html_fallback(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    src = next(s for s in store.all_sources() if s.detail_mode == "html")
    for s in store.all_sources():
        if s.id != src.id:
            store.set_enabled(s.id, False)

    raw_id = "9"
    from doubi.maccms.catalog import normalize_vod

    movie0 = normalize_vod({"vod_id": raw_id, "vod_name": "HTML片"}, src.name)
    movie0.source_id = src.id
    store.cache_detail(movie0)

    seen = {"html": 0, "json": 0}

    async def fake_fetch(url, **kw):
        if "ids=9" in url:
            seen["json"] += 1
            raise RuntimeError("HTTP 500")  # JSON 详情挂掉
        raise RuntimeError("unexpected")

    async def fake_text(url, **kw):
        seen["html"] += 1
        return "<h1>HTML片</h1><div class='sketch'>来自HTML</div>$https://h.com/1.m3u8"

    monkeypatch.setattr(mc, "fetch_json", fake_fetch)
    monkeypatch.setattr(mc, "_fetch_text", fake_text)
    detail = await mc.fetch_detail(movie0.id, store=store)
    assert seen["html"] >= 1
    assert detail.episodes and detail.episodes[0].url == "https://h.com/1.m3u8"
    # 成功的详情应回写缓存
    assert store.get_detail(detail.id).episodes


@pytest.mark.asyncio
async def test_fetch_detail_cross_source_fallback(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    from doubi.maccms.catalog import normalize_vod

    src = store.enabled_sources()[0]
    movie0 = normalize_vod({"vod_id": "5", "vod_name": "无集数片"}, src.name)
    movie0.source_id = src.id
    store.cache_detail(movie0)

    async def fake_fetch(url, **kw):
        if "wd=%E6%97%A0" in url or "wd=" in url:
            return json_body({"list": [
                {"vod_id": 77, "vod_name": "无集数片",
                 "vod_play_url": "第1集$https://alt.com/1.m3u8"},
            ]})
        # ids=5 详情返回空集数
        return json_body({"list": [{"vod_id": 5, "vod_name": "无集数片"}]})

    monkeypatch.setattr(mc, "_fetch_text", fake_fetch)
    detail = await mc.fetch_detail(movie0.id, store=store)
    assert detail.episodes
    assert detail.episodes[0].url == "https://alt.com/1.m3u8"


class TestResolveMedia:
    def test_direct_media_passthrough(self):
        assert mc.resolve_media_url.__name__ == "resolve_media_url"  # sanity

    @pytest.mark.asyncio
    async def test_direct_url_returned_untouched(self):
        out = await mc.resolve_media_url("https://x.com/v/1.m3u8?token=1")
        assert out == {"url": "https://x.com/v/1.m3u8?token=1", "resolved": False}

    @pytest.mark.asyncio
    async def test_share_page_extracts_m3u8(self, monkeypatch):
        async def fake_text(url, **kw):
            return "<html>var s='https://cdn.example/v/2/index.m3u8'</html>"

        monkeypatch.setattr(mc, "_fetch_text", fake_text)
        out = await mc.resolve_media_url("https://share.example/s/abc")
        assert out["resolved"] is True
        assert out["url"].endswith(".m3u8")

    @pytest.mark.asyncio
    async def test_ssrf_hosts_blocked(self):
        for url in ("http://127.0.0.1/s", "http://192.168.1.1/s",
                    "http://localhost/s", "http://10.0.0.1/s"):
            out = await mc.resolve_media_url(url)
            assert out["resolved"] is False

    @pytest.mark.asyncio
    async def test_fetch_failure_returns_original(self, monkeypatch):
        async def boom(url, **kw):
            raise RuntimeError("网络连接失败")

        monkeypatch.setattr(mc, "_fetch_text", boom)
        out = await mc.resolve_media_url("https://share.example/s/xyz")
        assert out == {"url": "https://share.example/s/xyz", "resolved": False}


class TestFriendlyError:
    def test_mapping(self):
        assert mc.friendly_error("HTTP 403") == "源拒绝访问 (HTTP 403)"
        assert mc.friendly_error("HTTP 502") == "源服务异常 (HTTP 502)"
        assert mc.friendly_error("timed out") == "请求超时"
        assert "网络连接失败" in mc.friendly_error("connect failed")
        assert mc.friendly_error("上游返回的不是有效 JSON") == "响应格式异常"


@pytest.mark.asyncio
async def test_douban_subjects_failure_returns_fallback(tmp_path, monkeypatch):
    store = make_store(tmp_path)

    async def boom(url, **kw):
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(mc, "fetch_douban_json", boom)
    payload = await mc.douban_subjects("movie", "热门", store=store)
    assert payload["subjects"] == []
    assert payload["fallback"] is True
    assert "豆瓣接口暂时不可用" in payload["error"]


@pytest.mark.asyncio
async def test_douban_tags_success_cached(tmp_path, monkeypatch):
    store = make_store(tmp_path)

    async def ok(url, **kw):
        return {"tags": ["热门", "科幻"]}

    monkeypatch.setattr(mc, "fetch_douban_json", ok)
    p1 = await mc.douban_tags("movie", store=store)
    assert p1["tags"] == ["热门", "科幻"]
    p2 = await mc.douban_tags("movie", store=store)
    assert p2["tags"] == ["热门", "科幻"]
