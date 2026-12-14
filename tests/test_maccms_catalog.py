"""doubi.maccms.catalog 纯函数测试（BeyondTV 协议移植的语义锁定）。

这些用例与 BeyondTV ``tests/catalog.test.js`` 的关键断言一一对应：
多线路播放地址解析、简介裸 m3u8 兜底、0 分占位归空、跨源去重、
HTML 详情页 m3u8 提取（含非凡专用规则）、豆瓣条目清洗。
"""

from __future__ import annotations

from doubi.maccms.catalog import (
    dedupe_by_title,
    extract_html_episodes,
    html_detail_to_vod,
    normalize_title_key,
    normalize_vod,
    sanitize_douban_subject,
)


class TestNormalizeVod:
    def test_basic_fields(self):
        m = normalize_vod({
            "vod_id": 42, "vod_name": "测试<b>片</b>",
            "vod_year": "2024", "vod_score": "8.5",
            "vod_area": "大陆", "vod_remarks": "更新至12集",
            "type_name": "剧情片",
        }, "测试源")
        assert m is not None
        assert m.id == "vod:测试源:42"
        assert m.title == "测试片"
        assert m.year == "2024"
        assert m.rating == "8.5"
        assert m.remarks == "更新至12集"
        assert m.genres == ["剧情片"]

    def test_missing_id_or_title_returns_none(self):
        assert normalize_vod({"vod_name": "只有名字"}) is None
        assert normalize_vod({"vod_id": 1}) is None
        assert normalize_vod(None) is None

    def test_rating_zero_placeholder_cleared(self):
        for bad in ("0", "0.0", "", None):
            m = normalize_vod({"vod_id": 1, "vod_name": "x", "vod_score": bad})
            assert m.rating == ""

    def test_multiline_play_url(self):
        m = normalize_vod({
            "vod_id": 1, "vod_name": "剧",
            "vod_play_from": "线路A$$$线路B",
            "vod_play_url": (
                "第1集$https://a.com/1.m3u8#第2集$https://a.com/2.m3u8"
                "$$$第1集$https://b.com/1.mp4"
            ),
        })
        assert [(e.title, e.url, e.line) for e in m.episodes] == [
            ("第1集", "https://a.com/1.m3u8", "线路A"),
            ("第2集", "https://a.com/2.m3u8", "线路A"),
            ("第1集", "https://b.com/1.mp4", "线路B"),
        ]

    def test_content_m3u8_fallback(self):
        m = normalize_vod({
            "vod_id": 1, "vod_name": "x",
            "vod_content": "观看地址 https://c.com/x.m3u8 重复 https://c.com/x.m3u8",
        })
        assert len(m.episodes) == 1
        assert m.episodes[0].url == "https://c.com/x.m3u8"
        # 简介只做标签/实体清洗与空白压缩（与 BeyondTV 同语义），URL 保留
        assert m.description == "观看地址 https://c.com/x.m3u8 重复 https://c.com/x.m3u8"

    def test_long_description_truncated(self):
        m = normalize_vod({
            "vod_id": 1, "vod_name": "x",
            "vod_content": "长" * 500,
        })
        assert m.description.endswith("…")
        assert len(m.description) <= 222


class TestDedupe:
    def test_same_title_keeps_better(self):
        a = normalize_vod({"vod_id": 1, "vod_name": "测试 电影", "vod_score": "6.0"}, "源A")
        b = normalize_vod({"vod_id": 2, "vod_name": "测试电影", "vod_score": "8.0"}, "源B")
        out = dedupe_by_title([a, b])
        assert len(out) == 1
        assert out[0].source == "源B"

    def test_more_episodes_wins_on_tie(self):
        a = normalize_vod({"vod_id": 1, "vod_name": "剧",
                           "vod_play_url": "1$https://a.com/1.m3u8"}, "源A")
        b = normalize_vod({"vod_id": 2, "vod_name": "剧",
                           "vod_play_url": "1$https://b.com/1.m3u8#2$https://b.com/2.m3u8"}, "源B")
        out = dedupe_by_title([a, b])
        assert len(out) == 1
        assert len(out[0].episodes) == 2

    def test_title_key_ignores_punct_and_case(self):
        assert normalize_title_key("Hello, World！") == "helloworld"
        assert normalize_title_key("测试　电影：第一部") == "测试电影第一部"


class TestHtmlEpisodes:
    def test_ffzy_dated_pattern(self):
        html = '$https://img.ffzy5.com/20240101/01_ab12cd34/index.m3u8'
        eps = extract_html_episodes(html, "ffzy")
        assert len(eps) == 1
        assert eps[0].url.endswith("/index.m3u8")

    def test_prefixed_then_bare(self):
        html = "$https://x.com/a.m3u8 plain https://y.com/b.m3u8"
        urls = [e.url for e in extract_html_episodes(html, "other")]
        assert urls == ["https://x.com/a.m3u8", "https://y.com/b.m3u8"]

    def test_dedupe_and_order(self):
        html = "$https://x.com/a.m3u8 $https://x.com/a.m3u8"
        assert len(extract_html_episodes(html)) == 1

    def test_html_detail_to_vod_uses_fallback_meta(self):
        fallback = normalize_vod({"vod_id": 7, "vod_name": "旧标题",
                                  "vod_pic": "https://p.com/1.jpg"}, "源X")
        html = (
            "<h1>新标题</h1><div class='sketch'>简介内容</div>"
            "$https://x.com/1.m3u8"
        )
        movie = html_detail_to_vod(html, "源X", "sx", fallback)
        assert movie.title == "新标题"
        assert movie.description == "简介内容"
        assert movie.poster == "https://p.com/1.jpg"
        assert movie.detail_mode == "html"
        assert len(movie.episodes) == 1


class TestDoubanSubject:
    def test_sanitize_ok(self):
        s = sanitize_douban_subject({
            "title": "片名", "cover": "https://c.com/1.jpg",
            "url": "https://movie.douban.com/subject/1/", "rate": "8.2",
        })
        assert s["title"] == "片名"
        assert s["rating"] == "8.2"
        assert s["id"] == "douban:https://movie.douban.com/subject/1/"

    def test_rejects_non_http_and_missing_title(self):
        assert sanitize_douban_subject({"title": "x", "cover": "javascript:1"})["poster"] == ""
        assert sanitize_douban_subject({"title": ""}) is None
        assert sanitize_douban_subject(None) is None
