import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml
from bs4 import BeautifulSoup

from swu_notice.analyzer import analysis
from swu_notice.cli import active_sources, main, prune_dead_links, repair_titles
from swu_notice.config import Settings
from swu_notice.fetcher import (
    USER_AGENT, FetchError, Fetcher, _publication_date, _section_urls, canonical_url, extract_detail_title, is_missing_response,
    is_noise_title, is_truncated_title, parse_atom, parse_feed, parse_rss, parse_vsb_list,
    parse_wemprss_json, prefer_full_title, public_campus_url,
)
from swu_notice.storage import Storage


CONFIG = Path(__file__).resolve().parents[1] / "config" / "sources.yaml"
SOURCES = {source["id"]: source for source in yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["sources"]}

# Reduced public-source fixtures, retaining the original listing markup and relative links.
FIXTURES = {
    "swu-main": ("""<li><a href="content_tz.jsp?urltype=news.NewsContentUrl&wbtreeid=1066&wbnewsid=29460"><div class="h4">校级通知</div><time><i></i>2026-12-01</time></a></li>""", "校级通知", "2026-12-01"),
    "swu-ugs": ("""<div class="article-list-item" id="line_u6_1"><a href="../info/1012/4686.htm" class="article-list-title">四六级考试考生须知</a><div class="article-list-date">[2026-12-07]</div></div>""", "四六级考试考生须知", "2026-12-07"),
    "swu-xsc": ("""<li><a href="../../info/1063/6853.htm"><div class="con_liebiao_cen_lb_cee_date"><strong>07</strong><span>2026-12</span></div><h3>奖学金拟推荐名单公示</h3><p>正文前导。</p></a></li>""", "奖学金拟推荐名单公示", "2026-12-07"),
    "swu-nic": ("""<li class="clearfix" id="line_u6_0"><div class="list-time fl"><p class="zkqkhyt">09</p><span>2026-11</span></div><a class="fr" href="../cont.jsp?urltype=news.NewsContentUrl&wbtreeid=1042&wbnewsid=2237"><p class="no-wrap">开展信息系统检查的通知</p><span>需校内人员查看的正文。</span></a></li>""", "开展信息系统检查的通知", "2026-11-09"),
    "cis-gztz": ("""<li class="wow fadeInUp" id="line_u5_0"><a href="../../info/1145/6130.htm"><div class="jxzxbox"><div class="jxzx_l"><h2>07</h2><p>2026-12</p></div><div class="jxzx_r"><h2>学位论文答辩安排公告</h2><p>答辩安排说明。</p></div></div></a></li>""", "学位论文答辩安排公告", "2026-12-07"),
    "swu-career": ("""<div class="information-area"><div class="content"><ul class="css-con1"><li><a href="/news/view/aid/342707/tag/tzgg">高校招录笔试通知</a><time>2026.12.04</time></li></ul></div></div>""", "高校招录笔试通知", "2026-12-04"),
}


class MockFetcher(Fetcher):
    def __init__(self, handler, proxy_url=None):
        super().__init__(proxy_url)
        self.handler = handler
        self.routes = []

    def _client(self, proxy=None, jar=None):
        self.routes.append(proxy)
        return httpx.Client(transport=httpx.MockTransport(self.handler), cookies=jar)


class FetcherTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("swu_notice.fetcher.random.uniform", return_value=0).start()

    def test_config_covers_required_colleges_and_disabled_templates(self):
        enabled = [source for source in SOURCES.values() if source.get("enabled", True)]
        self.assertEqual(50, len(enabled))
        self.assertEqual(40, len({source["college"] for source in enabled if source["type"] == "college"}))
        self.assertEqual(39, sum(bool(source.get("discover_sections")) for source in enabled))
        self.assertEqual(6, sum(source.get("enabled") is False for source in SOURCES.values()))
        ylpsy = SOURCES["college-ylpsy"]
        self.assertEqual("袁隆平书院（创新创业学院）", ylpsy["name"])
        self.assertEqual("袁隆平书院", ylpsy["college"])
        self.assertEqual("college", ylpsy["type"])
        self.assertIn("创新创业", ylpsy.get("school_scope_title_pattern", ""))

    def test_real_listing_structures_and_dates(self):
        for source_id, (html, title, published_at) in FIXTURES.items():
            with self.subTest(source_id=source_id):
                source = SOURCES[source_id]
                [notice] = parse_vsb_list(BeautifulSoup(html, "html.parser"), source["url"], source.get("selectors"))
                self.assertEqual((title, published_at), (notice["title"], notice["published_at"]))
                self.assertEqual(httpx.URL(source["url"]).host, httpx.URL(notice["url"]).host)

    def test_list_publication_ignores_title_preview_and_neighbor_dates(self):
        html = """
        <li><a href="../info/1057/5418.htm">
            <div class="con_bmgk_nero_lb_date"><em>12/16</em><span>2026</span></div>
            <div><h3>因公出访公示</h3><p>停留时间：2027.01.24-01.27</p></div>
        </a></li>
        <li><a href="../info/1057/2.htm"><h3>2025-03-04 会议</h3><p>截止日期：2025.02.20</p></a></li>
        <li><a href="../info/1057/3.htm">招募通知</a><span>[2025-01-02]</span></li>
        <div><a href="../info/1057/4.htm">甲通知</a><time>2025-04-01</time>
             <a href="../info/1057/5.htm">乙通知</a><time>2025-04-02</time></div>
        """
        records = parse_vsb_list(BeautifulSoup(html, "html.parser"), SOURCES["college-pharmacy"]["url"])
        self.assertEqual(["2026-12-16", None, "2025-01-02", None, None],
                         [record["published_at"] for record in records])

    def test_list_uses_own_link_date_and_split_sibling_date(self):
        html = """
        <div><a href="info/1/1.htm">旧通知<div class="time">2024-05-14</div></a>
             <a href="info/1/2.htm">新通知<div class="time">2025-12-21</div></a></div>
        <li><div class="timeer"><div>24</div><div>2025.12</div></div>
            <div><div><a href="info/1/3.htm">公示通知</a></div></div></li>
        <li><span>12.23/2025</span><a href="info/1/4.htm">项目公示</a></li>
        """
        records = parse_vsb_list(BeautifulSoup(html, "html.parser"), SOURCES["college-agronomy"]["url"])
        self.assertEqual(["2024-05-14", "2025-12-21", "2025-12-24", "2025-12-23"],
                         [record["published_at"] for record in records])

    def test_image_only_notice_section_respects_existing_sections_and_origin(self):
        home = """
        <a href="index/sylm/tzgg.htm"><img src="more.jpg"></a>
        <a href="https://outside.example/tzgg.htm">更多</a>
        <a href="xsdt.htm">学术动态</a><a href="other.htm">更多</a>
        """
        visited = []

        def handler(request):
            visited.append(request.url.path)
            return httpx.Response(200, text=home if request.url.path == "/" else "<ul></ul>")

        [result] = MockFetcher(handler).fetch_all([SOURCES["college-xwcm"]])
        self.assertIsNone(result.error)
        self.assertEqual(["/", "/xsdt.htm", "/index/sylm/tzgg.htm"], visited)

    def test_extra_notice_columns_do_not_expand_unrelated_topics(self):
        columns = "".join(f'<a href="{i}/tzgg.htm">通知公告</a>' for i in range(7))
        html = columns + '<a href="unrelated.htm">学术动态</a>'
        base = "https://csfzswz.swu.edu.cn/"
        self.assertEqual([base + f"{i}/tzgg.htm" for i in range(7)],
                         _section_urls(BeautifulSoup(html, "html.parser"), base))

    def test_publication_date_keeps_same_day_timestamp(self):
        with patch("swu_notice.fetcher.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 24, 23, 59)
            stamp = "2026-12-24T12:00:00+08:00"
            self.assertEqual(stamp, _publication_date(stamp))
            self.assertIsNone(_publication_date("2026-12-25T00:00:00+08:00"))

    def test_explicit_detail_date_overrides_list_but_body_and_future_dates_do_not(self):
        for marker, expected in (
            ("发布时间：2025-12-16 14:43:58", "2025-12-16"),
            ("发布日期：<span>2025年12月16日</span>", "2025-12-16"),
            ('<div class="article-datas"><span>2025-12-16</span>来源：学院</div>', "2025-12-16"),
            ("发布时间2025-12-16", "2025-12-16"),
            ("日期：2025年12月16日", "2025-12-16"),
            ("发布者：  时间：2025-12-16 浏览：", "2025-12-16"),
            ('<span class="con_doc_cen_title_info"><link><span>2025年12月16日</span></span>', "2025-12-16"),
            ('<time datetime="2025-12-16">活动日</time>', "2025-12-15"),
            ("发布时间：2999-01-24", "2025-12-15"),
            ("发布时间：2025-02-30", "2025-12-15"),
            ("", "2025-12-15"),
        ):
            with self.subTest(marker=marker):
                html = f'<p>{marker}</p><div id="vsb_content">附件发布时间：2024-12-16</div>'
                fetcher = MockFetcher(lambda req: httpx.Response(200, text=html))
                item = {"url": "https://pharmacy.swu.edu.cn/info/1057/1.htm",
                        "title": "出访信息公示", "published_at": "2025-12-15"}
                self.assertEqual(expected, fetcher._detail(item, SOURCES["college-pharmacy"], {})["published_at"])

    def test_future_publication_date_does_not_discard_notice(self):
        html = '<li><a href="info/1/2.htm">活动通知</a><time>2999-01-24</time></li>'
        [notice] = parse_vsb_list(BeautifulSoup(html, "html.parser"), SOURCES["swu-xsc"]["url"])
        self.assertIsNone(notice["published_at"])
        rss = b'<rss><channel><item><title>News</title><link>https://example.org/post</link><pubDate>2999-01-24</pubDate></item></channel></rss>'
        [news] = parse_rss(rss, "https://feed.example.org/")
        self.assertIsNone(news["published_at"])

    def test_atrust_and_auto_routing_preserve_safe_campus_link(self):
        source = SOURCES["swu-main"]
        html = FIXTURES[source["id"]][0].replace("29460", "29460&token=private-token")

        def handler(request):
            if request.url.path.endswith("tzgg.htm"):
                return httpx.Response(200, text=html)
            return httpx.Response(200, text='<article>发布范围：校内可见。私有正文。</article>')

        proxy = "socks5://atrust:1080"
        fetcher = MockFetcher(handler, proxy)
        [result] = fetcher.fetch_all([source])
        [notice] = result.records
        self.assertEqual([None, proxy], fetcher.routes)
        self.assertTrue(notice["campus_only"])
        self.assertIn("私有正文", notice["body_text"])
        self.assertIn("wbnewsid=29460", notice["public_url"])
        self.assertNotIn("private-token", notice["public_url"])

        fetcher = MockFetcher(handler, proxy)
        fetcher.fetch_all([source | {"proxy": "atrust"}])
        self.assertEqual([proxy, proxy], fetcher.routes)

        fetcher = MockFetcher(handler)
        [result] = fetcher.fetch_all([source])
        [notice] = result.records
        self.assertEqual([None, None], fetcher.routes)
        self.assertTrue(notice["campus_only"])
        self.assertFalse(notice["detail_pending"])
        self.assertIn("私有正文", notice["body_text"])

        def inaccessible(request):
            if request.url.path.endswith("tzgg.htm"):
                return httpx.Response(200, text=html)
            return httpx.Response(403)

        fetcher = MockFetcher(inaccessible)
        [result] = fetcher.fetch_all([source])
        [notice] = result.records
        self.assertEqual([None, None], fetcher.routes)
        self.assertTrue(notice["campus_only"])
        self.assertTrue(notice["detail_pending"])
        self.assertEqual("", notice["body_text"])

    def test_gjc_wzc_nr_auth_redirect_retries_via_atrust_and_pending_without_proxy(self):
        source = SOURCES["swu-gjc"]
        self.assertEqual("auto", source.get("proxy"))
        list_html = '<li><a href="wzc_nr.jsp?urltype=news.NewsContentUrl&wbtreeid=1114&wbnewsid=7240&token=private-token">因公出国公示</a><span>2026-12-07</span></li>'
        proxy = "http://127.0.0.1:8888"

        def make_handler(fetcher_ref):
            def handler(request):
                if request.url.path.endswith("/tzgg.htm"):
                    return httpx.Response(200, text=list_html)
                if request.url.path == "/system/resource/code/auth/auth.htm":
                    return httpx.Response(200, text="<html><title>系统提示</title><body>仅限校内访问，请使用校园网访问。</body></html>")
                if request.url.path == "/wzc_nr.jsp":
                    if fetcher_ref[0].routes[-1] != proxy:
                        return httpx.Response(302, headers={"Location": "/system/resource/code/auth/auth.htm"})
                    return httpx.Response(200, text='<div id="vsb_content">出国团组校内公示正文。</div>')
                return httpx.Response(404)
            return handler

        holder = [None]
        fetcher = MockFetcher(make_handler(holder), proxy)
        holder[0] = fetcher
        [result] = fetcher.fetch_all([source])
        [notice] = result.records
        self.assertEqual([None, None, proxy], fetcher.routes)
        self.assertTrue(notice["campus_only"])
        self.assertFalse(notice["detail_pending"])
        self.assertIn("出国团组校内公示正文", notice["body_text"])
        self.assertEqual(
            "https://gjc.swu.edu.cn/wzc_nr.jsp?urltype=news.NewsContentUrl&wbtreeid=1114&wbnewsid=7240",
            notice["public_url"],
        )

        no_proxy_holder = [None]
        no_proxy_fetcher = MockFetcher(make_handler(no_proxy_holder))
        no_proxy_holder[0] = no_proxy_fetcher
        [pending_result] = no_proxy_fetcher.fetch_all([source])
        [pending_notice] = pending_result.records
        self.assertEqual([None, None], no_proxy_fetcher.routes)
        self.assertTrue(pending_notice["campus_only"])
        self.assertTrue(pending_notice["detail_pending"])
        self.assertEqual("", pending_notice["body_text"])

    def test_detail_date_marker_and_already_known_url(self):
        source = SOURCES["swu-xsc"]
        detail_url = "https://xsc.swu.edu.cn/info/1063/6853.htm"

        def handler(request):
            if str(request.url) == detail_url:
                return httpx.Response(200, text='<span>发布时间：2026-12-07</span><article>发布范围：校内可见。要点。</article>')
            return httpx.Response(200, text='<li><a href="../../info/1063/6853.htm">测试通知</a></li>')

        fetcher = MockFetcher(handler)
        [result] = fetcher.fetch_all([source])
        [notice] = result.records
        self.assertEqual("2026-12-07", notice["published_at"])
        self.assertTrue(notice["campus_only"])
        self.assertEqual([None, None], fetcher.routes)

        fetcher = MockFetcher(handler)
        [result] = fetcher.fetch_all([source], {detail_url: True})
        [notice] = result.records
        self.assertTrue(notice["campus_only"])
        self.assertTrue(notice["metadata_only"])
        self.assertEqual([None], fetcher.routes)

    def test_cas_redirect_restricts_and_retries_content(self):
        source = SOURCES["swu-xsc"]

        def handler(request):
            if request.url.path.endswith("tzgg.htm"):
                return httpx.Response(200, text=FIXTURES["swu-xsc"][0])
            self.assertEqual("xsc.swu.edu.cn", request.url.host)
            return httpx.Response(302, headers={"Location": "https://uaaap.swu.edu.cn/cas/login"})

        [result] = MockFetcher(handler).fetch_all([source])
        [notice] = result.records
        self.assertTrue(notice["campus_only"])
        self.assertTrue(notice["detail_pending"])

    def test_homepage_discovers_three_sections_including_competitions_and_deduplicates(self):
        source = SOURCES["college-ai"]
        home = """<ul><li><a href="notice.htm">通知公告</a></li><li><a href="contest.htm">学科竞赛</a></li><li><a href="innovation.htm">双创动态</a></li><li><a href="events.htm">学术动态</a></li></ul>
        <li><a href="info/111/222.htm">同一公告</a><time>2026/12/07</time></li>"""
        visited = []

        def handler(request):
            visited.append(request.url.path)
            if request.url.path == "/":
                return httpx.Response(200, text=home)
            if request.url.path == "/notice.htm":
                return httpx.Response(200, text='<li><a href="info/111/222.htm">同一公告</a></li>')
            if request.url.path == "/contest.htm":
                return httpx.Response(200, text='<li><a href="info/111/333.htm">另一公告</a></li>')
            if request.url.path == "/innovation.htm":
                return httpx.Response(200, text='<li><a href="info/111/444.htm">双创竞赛公告</a></li>')
            return httpx.Response(200, text='<article>公告正文</article>')

        [result] = MockFetcher(handler).fetch_all([source])
        self.assertEqual(3, len(result.records))
        self.assertEqual(
            ["/", "/notice.htm", "/contest.htm", "/innovation.htm",
             "/info/111/222.htm", "/info/111/333.htm", "/info/111/444.htm"],
            visited,
        )

    def test_rss_body_url_and_known_campus_upgrade(self):
        feed_url = "http://we-mp-rss:8001/feed/test.rss"
        article_url = "https://mp.weixin.qq.com/s/test"
        xml = f"""<rss version="2.0"><channel><item><title>报名通知</title><link>{article_url}</link>
        <pubDate>Sun, 06 Dec 2026 17:00:00 GMT</pubDate><description><![CDATA[<p>仅限校内，欢迎报名。</p>]]></description>
        </item></channel></rss>"""
        [notice] = parse_rss(xml, feed_url)
        self.assertEqual("2026-12-07", notice["published_at"])
        self.assertEqual("仅限校内，欢迎报名。", notice["body_text"])
        fetcher = MockFetcher(lambda request: httpx.Response(200, text=xml))
        [result] = fetcher.fetch_all([{"id": "rss", "adapter": "rss", "url": feed_url}], {article_url: False})
        [notice] = result.records
        self.assertTrue(notice["campus_only"])
        self.assertTrue(notice["metadata_only"])

    def test_noise_titles_nav_chrome_and_detail_title_rescue(self):
        for text in ("", " ", "·", "28", "03", "2026-12-04", "2026年12月", "12-04", "12月4日", "详情", "查看详情", "更多", "more", "DETAIL"):
            self.assertTrue(is_noise_title(text), text)
        for text in ("通知", "数学建模竞赛报名", "2026年12月四六级考试考生须知"):
            self.assertFalse(is_noise_title(text), text)

        html = """
        <header><a href="info/1/1.htm">学院简介</a></header>
        <nav class="main-nav"><a href="info/1/2.htm">现任领导</a></nav>
        <div class="friendlink"><a href="info/1/3.htm">纪委信箱</a></div>
        <div class="quick-links"><a href="info/1/4.htm">学院简介</a></div>
        <ul>
          <li id="line_u5_0" class="nav-row"><a href="info/1/10.htm"><div class="date"><h2>28</h2><p>2026-12</p></div><h2>音乐学院关于举办期末音乐会的通知</h2></a></li>
          <li><a href="info/1/11.htm" title="2026-12-04"><span>·</span><span>NEW</span><span>关于开展大学生创新项目申报的通知</span></a></li>
          <li><a href="info/1/12.htm"><img src="banner.jpg" /></a></li>
          <li><a href="info/1/13.htm"><span>15</span><span>2026-12-04</span></a></li>
        </ul>
        """
        items = parse_vsb_list(BeautifulSoup(html, "html.parser"), "https://music.swu.edu.cn/")
        self.assertEqual(
            [("https://music.swu.edu.cn/info/1/10.htm", "音乐学院关于举办期末音乐会的通知"),
             ("https://music.swu.edu.cn/info/1/11.htm", "关于开展大学生创新项目申报的通知")],
            [(item["url"], item["title"]) for item in items],
        )

        detail_html = '<form name="_newscontent_fromname"><h3>工程技术学院关于开展实验室安全检查的通知</h3></form><article>正文</article>'
        self.assertEqual(
            "工程技术学院关于开展实验室安全检查的通知",
            extract_detail_title(BeautifulSoup(detail_html, "html.parser")),
        )
        title_fallback_html = "<html><head><title>2026-2027学年奖学金评审通知-音乐学院</title></head><body><h1>28</h1></body></html>"
        self.assertEqual(
            "2026-2027学年奖学金评审通知",
            extract_detail_title(BeautifulSoup(title_fallback_html, "html.parser")),
        )

        source = {"id": "music", "name": "音乐学院", "type": "college", "adapter": "vsb-auto",
                  "url": "https://music.swu.edu.cn/"}
        fetcher = MockFetcher(
            lambda request: httpx.Response(200, text=detail_html)
            if request.url.path == "/info/1/20.htm"
            else httpx.Response(200, text="")
        )
        rescued = fetcher._detail({"url": "https://music.swu.edu.cn/info/1/20.htm", "title": "28", "published_at": None}, source, {})
        self.assertEqual("工程技术学院关于开展实验室安全检查的通知", rescued["title"])

    def test_wemprss_json_atom_college_inference_and_fallback(self):
        feed_url = "http://127.0.0.1:8001/feed/all.json"
        json_payload = json.dumps({
            "items": [
                {
                    "url": "https://mp.weixin.qq.com/s/cis-1",
                    "title": "计信学院奖学金评选通知",
                    "date_published": 1796576400,
                    "mp_name": "计信学院官微",
                    "content_html": "<p>请各位同学按时申请。</p>",
                },
                {
                    "url": "http://127.0.0.1:8001/internal/same-host",
                    "title": "应过滤的同源链接",
                },
                {
                    "url": "https://mp.weixin.qq.com/s/no-title",
                    "title": "   ",
                },
            ]
        })
        [json_record] = parse_wemprss_json(json_payload, feed_url)
        self.assertEqual("计信学院官微", json_record["account_name"])
        self.assertEqual("计算机与信息科学学院 / 软件学院", json_record["college"])
        self.assertEqual("2026-12-07", json_record["published_at"])
        self.assertEqual([], parse_wemprss_json("[]", feed_url))
        self.assertEqual([], parse_wemprss_json('{"items": []}', feed_url))

        atom_payload = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>本科生选课通知</title>
            <link rel="alternate" href="https://mp.weixin.qq.com/s/atom-1" />
            <published>2026-12-06T17:00:00Z</published>
            <author><name>计算机与信息科学学院</name></author>
            <content type="html">&lt;p&gt;按时选课。&lt;/p&gt;</content>
          </entry>
        </feed>"""
        [atom_record] = parse_feed(atom_payload, "http://127.0.0.1:8001/feed/all.atom")
        self.assertEqual("2026-12-07", atom_record["published_at"])
        self.assertEqual("计算机与信息科学学院 / 软件学院", atom_record["college"])
        self.assertEqual("按时选课。", atom_record["body_text"])

        visited = []

        def fallback_handler(request):
            visited.append(str(request.url))
            if request.url.path == "/feed/all.json":
                return httpx.Response(404)
            if request.url.path == "/feed/all.atom":
                return httpx.Response(200, text=atom_payload)
            return httpx.Response(500)

        with patch.dict(os.environ, {"WEMPRSS_BASE_URL": "http://wemprss.local:9000/"}):
            [res] = MockFetcher(fallback_handler).fetch_all([SOURCES["wechat-all"]])
        self.assertIsNone(res.error)
        self.assertEqual(1, len(res.records))
        self.assertEqual(
            ["http://wemprss.local:9000/feed/all.json", "http://wemprss.local:9000/feed/all.atom"],
            visited,
        )

        [empty_res] = MockFetcher(lambda _r: httpx.Response(200, text="[]")).fetch_all([SOURCES["wechat-all"]])
        self.assertIsNone(empty_res.error)
        self.assertEqual([], empty_res.records)

        [err_res] = MockFetcher(lambda _r: httpx.Response(502)).fetch_all([SOURCES["wechat-all"]])
        self.assertIsNotNone(err_res.error)

    def test_active_sources_and_repair_titles_cli(self):
        with patch.dict(os.environ, {"WEMPRSS_BASE_URL": ""}):
            ids = {source["id"] for source in active_sources(Settings())}
            self.assertNotIn("wechat-all", ids)
        with patch.dict(os.environ, {"WEMPRSS_BASE_URL": "http://127.0.0.1:8001"}):
            ids = {source["id"] for source in active_sources(Settings())}
            self.assertIn("wechat-all", ids)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = Storage(root / "private")
            source = {"id": "music", "name": "音乐学院", "type": "college", "url": "https://music.swu.edu.cn/"}
            storage.record_source(source, [
                {**analysis(True, 60), "title": "28", "url": "https://music.swu.edu.cn/info/1/100.htm",
                 "published_at": "2026-12-04", "visibility": "public"},
                {**analysis(True, 60), "title": "学院简介", "url": "https://music.swu.edu.cn/info/1/101.htm",
                 "published_at": None, "visibility": "public"},
                {**analysis(True, 60), "title": "03", "url": "https://music.swu.edu.cn/info/1/102.htm",
                 "published_at": "2026-12-04", "visibility": "public"},
                {**analysis(True, 60), "title": "15", "url": "https://music.swu.edu.cn/info/1/103.htm",
                 "published_at": "2026-12-04", "visibility": "campus_only"},
            ])

            def detail_handler(request):
                if request.url.path == "/info/1/100.htm":
                    return httpx.Response(200, text='<div class="wzxq_title">音乐学院期末排练通知</div>')
                if request.url.path == "/info/1/103.htm":
                    return httpx.Response(403)
                return httpx.Response(404)

            with patch.dict(os.environ, {"DATA_DIR": str(root / "private"), "PUBLIC_DIR": str(root / "public")}):
                settings = Settings()
                summary = repair_titles(settings, storage, MockFetcher(detail_handler))
                self.assertEqual({"repaired": 1, "hidden": 2, "remaining": 1}, summary)
                exported = json.loads((root / "public" / "notices.json").read_text(encoding="utf-8"))
                self.assertEqual({"音乐学院期末排练通知", "15"}, {item["title"] for item in exported})

                stdout = io.StringIO()
                with patch("swu_notice.cli.Fetcher", return_value=MockFetcher(detail_handler)), redirect_stdout(stdout):
                    self.assertEqual(0, main(["repair-titles"]))
                self.assertEqual({"repaired": 0, "hidden": 0, "remaining": 1}, json.loads(stdout.getvalue()))

            def atrust_handler(request):
                if request.url.path == "/info/1/103.htm":
                    return httpx.Response(200, text='<div class="wzxq_title">校内重点专项通知</div>')
                return httpx.Response(404)

            with patch.dict(os.environ, {
                "DATA_DIR": str(root / "private"),
                "PUBLIC_DIR": str(root / "public"),
                "ATRUST_PROXY_URL": "socks5://atrust:1080",
            }):
                settings = Settings()
                proxy_fetcher = MockFetcher(atrust_handler, settings.proxy_url)
                summary2 = repair_titles(settings, storage, proxy_fetcher)
                self.assertEqual({"repaired": 1, "hidden": 0, "remaining": 0}, summary2)
                self.assertEqual([settings.proxy_url], proxy_fetcher.routes)
                exported2 = {item["title"]: item for item in json.loads((root / "public" / "notices.json").read_text(encoding="utf-8"))}
                self.assertIn("校内重点专项通知", exported2)
                self.assertTrue(exported2["校内重点专项通知"]["campus_only"])
                self.assertNotIn("summary", exported2["校内重点专项通知"])

    def test_noise_cta_nav_truncation_and_prefer_full_title(self):
        for text in ("查看详细", "【查看详细】", ">>查看详细", "NEW", "置顶"):
            self.assertTrue(is_noise_title(text), text)
        for text in ("关于开展2026年...", "关于开展2026年…", "关于开展2026年......", "关于开展... [置顶]",
                     "关于开展2026年...的通知", "International Confer...ence"):
            self.assertTrue(is_truncated_title(text), text)
        for text in ("关于开展2026年国家奖学金评审的通知", "第244期 | 电影史——从『重写』到『重构』",
                     "“……”的哲学意蕴", "2026.12.04 通知"):
            self.assertFalse(is_truncated_title(text), text)

        self.assertEqual("完整标题", prefer_full_title("【查看详细】", "完整标题"))
        self.assertEqual("关于开展2026年国家奖学金评审的通知", prefer_full_title("关于开展2026年...", "关于开展2026年国家奖学金评审的通知"))
        self.assertEqual("关于开展2026年国家奖学金评审的通知", prefer_full_title("关于开展2026年 国家", "关于开展2026年国家奖学金评审的通知"))
        self.assertEqual("关于开展2026年本科生...", prefer_full_title("关于开展2026年...", "关于开展2026年本科生..."))
        self.assertEqual("完整标题不可被覆盖", prefer_full_title("完整标题不可被覆盖", "查看详细"))
        self.assertEqual("完整标题不可被覆盖", prefer_full_title("完整标题不可被覆盖", "截断标题..."))
        self.assertEqual("完整标题不可被覆盖", prefer_full_title("完整标题不可被覆盖", "通知公告"))

        nav_html = """
        <li><a href="info/1/1.htm">学科专业</a></li>
        <li><a href="info/1/2.htm">常用电话</a></li>
        <li><a href="info/1/3.htm">【查看详细】</a></li>
        <li><a href="info/1/4.htm">学科专业调整通知</a><span>2026-12-08</span></li>
        """
        items = parse_vsb_list(BeautifulSoup(nav_html, "html.parser"), "https://math.swu.edu.cn/")
        self.assertEqual([("https://math.swu.edu.cn/info/1/4.htm", "学科专业调整通知")], [(i["url"], i["title"]) for i in items])

    def test_canonical_url_and_public_campus_url(self):
        self.assertEqual(
            "https://www.swu.edu.cn/info/1012/4686.htm?a=1",
            canonical_url("  https://www.swu.edu.cn/info/1012/4686.htm;JSESSIONID=ABC123.node1?a=1#top \n"),
        )
        self.assertEqual(
            "https://cis.swu.edu.cn/content.jsp?wbnewsid=123",
            canonical_url("/content.jsp;jsessionid=xyz?wbnewsid=123", "https://cis.swu.edu.cn/tzgg.htm"),
        )
        self.assertEqual(
            "https://swu.edu.cn/custom_detail.jsp?urltype=news.NewsContentUrl&wbtreeid=1001&wbnewsid=12345678901234567890&wbcontentid=77&wbnewsid2=88&wbtreeid2=99",
            public_campus_url(
                "https://swu.edu.cn/custom_detail.jsp?urltype=news.NewsContentUrl&wbtreeid=1001"
                "&wbnewsid=12345678901234567890&wbcontentid=77&wbnewsid2=88&wbtreeid2=99&token=secret#frag"
            ),
        )
        self.assertEqual(
            "https://example.org/custom_detail.jsp",
            public_campus_url("https://example.org/custom_detail.jsp?wbnewsid=123#frag"),
        )

    def test_title_extraction_attr_chunks_and_detail_chrome(self):
        html = """
        <ul>
          <li id="line_u5_0">
            <a href="info/1/10.htm" title="关于开展2026年本科生国家奖学金评审工作的通知">
              <div class="title">关于开展2026年本科生...</div>
            </a>
          </li>
          <li id="line_u5_1">
            <a href="info/1/11.htm" title="关于开展2026年...">
              <span>关于开展</span><span>2026年</span><span>研究生创新基金申报的通知</span>
            </a>
          </li>
          <li id="line_u5_2" class="item-row">
            <a href="info/1/12.htm" class="article-list-title" title="关于开展2026年学术论坛暨颁奖典礼的通知">关于开展2026年学术论坛</a>
          </li>
        </ul>
        """
        items = parse_vsb_list(BeautifulSoup(html, "html.parser"), "https://cis.swu.edu.cn/")
        self.assertEqual(
            [
                "关于开展2026年本科生国家奖学金评审工作的通知",
                "关于开展2026年研究生创新基金申报的通知",
                "关于开展2026年学术论坛暨颁奖典礼的通知",
            ],
            [item["title"] for item in items],
        )
        sel_items = parse_vsb_list(
            BeautifulSoup(html, "html.parser"),
            "https://cis.swu.edu.cn/",
            {"item": "li.item-row", "title": "a.article-list-title"},
        )
        self.assertEqual(["关于开展2026年学术论坛暨颁奖典礼的通知"], [item["title"] for item in sel_items])

        chrome_detail = """
        <html><head><title>关于举办专题讲座的通知 - 通知公告 - 西南大学本科生院</title></head>
        <body>
          <header><h1>西南大学本科生院</h1></header>
          <nav class="main-nav"><h2>导航菜单</h2></nav>
          <div class="article-header"><h1>关于举办专题讲座的通知</h1></div>
        </body></html>
        """
        self.assertEqual("关于举办专题讲座的通知", extract_detail_title(BeautifulSoup(chrome_detail, "html.parser")))

        title_suffix_only = """
        <html><head><title>2026年春季学期选课工作通知 - 通知公告 - 西南大学本科生院</title></head>
        <body><header><h1>西南大学本科生院</h1></header></body></html>
        """
        self.assertEqual("2026年春季学期选课工作通知", extract_detail_title(BeautifulSoup(title_suffix_only, "html.parser")))

        for missing_title in ("通知不存在", "文章不存在", "信息不存在", "页面不存在", "404 Not Found"):
            missing_soup = BeautifulSoup(f"<html><head><title>{missing_title} - 西南大学</title></head><body><h1>{missing_title}</h1></body></html>", "html.parser")
            self.assertIsNone(extract_detail_title(missing_soup), missing_title)

    def test_discover_sections_merge_detail_upgrade_ua_and_missing_detection(self):
        self.assertIn("Chrome/", USER_AGENT)
        fetcher_headers = {}
        source = {**SOURCES["college-ai"], "url": "https://ai.swu.edu.cn/"}
        home_html = """
        <ul><li><a href="tzgg.htm">通知公告</a></li></ul>
        <li id="line_u1_0"><a href="info/100/1.htm">人工智能学院关于开展2026年...</a></li>
        <li id="line_u1_1"><a href="info/100/2.htm">人工智能学院关于开展2026年本科生</a><time>2026-12-08</time></li>
        <li id="line_u1_2"><a href="info/100/3.htm">已删除死链通知</a><time>2026-12-08</time></li>
        <li id="line_u1_3"><a href="info/100/4.htm">空壳页面通知</a><time>2026-12-08</time></li>
        <li id="line_u1_4"><a href="info/100/5.htm">临时故障通知</a><time>2026-12-08</time></li>
        """
        section_html = """
        <li id="line_u2_0"><a href="info/100/1.htm">人工智能学院关于开展2026年科研项目申报的通知</a><time>2026-12-07</time></li>
        """
        empty_shell = """
        <!DOCTYPE html><html><head><title>人工智能学院</title></head>
        <body><header><nav>导航</nav></header><main></main><footer>页脚</footer></body></html>
        """

        def handler(request):
            fetcher_headers["ua"] = request.headers.get("User-Agent")
            path = request.url.path
            if path == "/":
                return httpx.Response(200, text=home_html)
            if path == "/tzgg.htm":
                return httpx.Response(200, text=section_html)
            if path == "/info/100/1.htm":
                return httpx.Response(200, text='<div id="vsb_content_2">科研项目申报正文。</div>')
            if path == "/info/100/2.htm":
                return httpx.Response(200, text='<div class="wzxq_title">人工智能学院关于开展2026年本科生创新训练的通知</div><div class="aContent">创新训练正文。</div>')
            if path == "/info/100/3.htm":
                return httpx.Response(404)
            if path == "/info/100/4.htm":
                return httpx.Response(200, text=empty_shell)
            if path == "/info/100/5.htm":
                return httpx.Response(503)
            return httpx.Response(404)

        real_client = Fetcher()._client()
        try:
            self.assertEqual(USER_AGENT, real_client.headers["User-Agent"])
        finally:
            real_client.close()

        [res] = MockFetcher(handler).fetch_all([source])
        by_url = {rec["url"]: rec for rec in res.records}
        r1 = by_url["https://ai.swu.edu.cn/info/100/1.htm"]
        self.assertEqual("人工智能学院关于开展2026年科研项目申报的通知", r1["title"])
        self.assertEqual("2026-12-07", r1["published_at"])
        self.assertIn("科研项目申报正文", r1["body_text"])
        self.assertFalse(r1["missing"])

        r2 = by_url["https://ai.swu.edu.cn/info/100/2.htm"]
        self.assertEqual("人工智能学院关于开展2026年本科生创新训练的通知", r2["title"])
        self.assertIn("创新训练正文", r2["body_text"])

        r3 = by_url["https://ai.swu.edu.cn/info/100/3.htm"]
        self.assertTrue(r3["missing"])
        self.assertFalse(r3["detail_pending"])

        r4 = by_url["https://ai.swu.edu.cn/info/100/4.htm"]
        self.assertTrue(r4["missing"])
        self.assertFalse(r4["detail_pending"])

        r5 = by_url["https://ai.swu.edu.cn/info/100/5.htm"]
        self.assertFalse(r5["missing"])
        self.assertTrue(r5["detail_pending"])

        # Synthetic minimal fixtures, media/PDF-only VSB pages, and transient VSB errors must not trigger missing.
        self.assertFalse(is_missing_response(httpx.Response(200, text="<html><head><title>标题</title></head><body><h1>28</h1></body></html>")))
        self.assertFalse(is_missing_response(httpx.Response(200, text='<html><head><title>通知</title></head><body><header></header><form name="_newscontent_fromname"><div id="vsb_content"><img src="a.jpg"/></div></form></body></html>')))
        self.assertFalse(is_missing_response(httpx.Response(200, text='<html><head><title>讲座-经济管理学院</title></head><body><header></header><div id="vsb_content"><div class="v_news_content"><p><img src="/__local/a.jpg"/></p></div></div><footer></footer></body></html>')))
        self.assertFalse(is_missing_response(httpx.Response(200, text='<html><head><title>招生简章-教育学部</title></head><body><header></header><div id="vsb_content"><div class="v_news_content"><script>showVsbpdfIframe("/__local/a.pdf")</script></div></div><footer></footer></body></html>')))
        self.assertFalse(is_missing_response(httpx.Response(200, text='<html><head><title>国际文化节-国际学院</title></head><body><header></header><main><img src="/__local/photo.jpg"/></main><footer></footer></body></html>')))
        self.assertFalse(is_missing_response(httpx.Response(200, text='<html><head><title>系统提示</title></head><body>当前页面发生错误，请联系管理员（错误标识码：1X6NV），或稍后重试</body></html>')))
        self.assertTrue(is_missing_response(httpx.Response(200, text=empty_shell)))
        self.assertTrue(is_missing_response(httpx.Response(410)))
        self.assertTrue(is_missing_response(httpx.Response(200, text="<html><head><title>文章不存在-西南大学</title></head><body><p>文章不存在</p></body></html>")))

    def test_repair_titles_truncated_and_prune_dead_links_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = Storage(root / "private")
            source = {"id": "college-yyyl", "name": "园艺园林学院", "type": "college", "url": "https://yyyl.swu.edu.cn/"}
            storage.record_source(source, [
                {**analysis(True, 60), "title": "关于开展2026年...", "url": "https://yyyl.swu.edu.cn/info/1/10.htm",
                 "published_at": "2026-12-08", "visibility": "public"},
                {**analysis(True, 60), "title": "关于2026年奖学金...", "url": "https://yyyl.swu.edu.cn/info/1/11.htm",
                 "published_at": "2026-12-08", "visibility": "public"},
                {**analysis(True, 60), "title": "超时保留截断标题...", "url": "https://yyyl.swu.edu.cn/info/1/12.htm",
                 "published_at": "2026-12-08", "visibility": "public"},
                {**analysis(True, 60), "title": "正常公开通知", "url": "https://yyyl.swu.edu.cn/info/1/13.htm",
                 "published_at": "2026-12-08", "visibility": "public"},
                {**analysis(True, 60), "title": "已删除410通知", "url": "https://yyyl.swu.edu.cn/info/1/14.htm",
                 "published_at": "2026-12-08", "visibility": "public"},
                {**analysis(True, 60), "title": "校内空壳死链", "url": "https://yyyl.swu.edu.cn/info/1/15.htm",
                 "published_at": "2026-12-08", "visibility": "campus_only"},
                {**analysis(True, 60), "title": "校内有效通知", "url": "https://yyyl.swu.edu.cn/info/1/16.htm",
                 "published_at": "2026-12-08", "visibility": "campus_only"},
            ])

            empty_shell = "<html><head><title>园艺园林学院</title></head><body><nav>nav</nav><footer>foot</footer></body></html>"

            def handler(request):
                path = request.url.path
                if path == "/info/1/10.htm":
                    return httpx.Response(200, text='<div class="wzxq_title">关于开展2026年科研立项的通知</div><div id="vsb_content">正文</div>')
                if path == "/info/1/11.htm":
                    return httpx.Response(503)
                if path == "/info/1/12.htm":
                    raise httpx.ConnectTimeout("timeout")
                if path == "/info/1/13.htm":
                    return httpx.Response(200, text='<div id="vsb_content">有效正文</div>')
                if path == "/info/1/14.htm":
                    return httpx.Response(410)
                if path == "/info/1/15.htm":
                    return httpx.Response(200, text=empty_shell)
                if path == "/info/1/16.htm":
                    return httpx.Response(200, text='<div id="vsb_content">校内正文</div>')
                return httpx.Response(404)

            with patch.dict(os.environ, {
                "DATA_DIR": str(root / "private"),
                "PUBLIC_DIR": str(root / "public"),
                "ATRUST_PROXY_URL": "socks5://atrust:1080",
            }):
                settings = Settings()
                rep = repair_titles(settings, storage, MockFetcher(handler, settings.proxy_url))
                self.assertEqual({"repaired": 1, "hidden": 0, "remaining": 2}, rep)

                stdout = io.StringIO()
                with patch("swu_notice.cli.Fetcher", return_value=MockFetcher(handler, settings.proxy_url)), redirect_stdout(stdout):
                    self.assertEqual(0, main(["prune-dead"]))
                prune_res = json.loads(stdout.getvalue())
                self.assertEqual({"checked": 7, "pruned": 2}, prune_res)

                exported_titles = {item["title"] for item in json.loads((root / "public" / "notices.json").read_text(encoding="utf-8"))}
                self.assertEqual({
                    "关于开展2026年科研立项的通知",
                    "关于2026年奖学金...",
                    "超时保留截断标题...",
                    "正常公开通知",
                    "校内有效通知",
                }, exported_titles)
                with storage.connect() as db:
                    dead_rows = db.execute(
                        "SELECT title, is_notice, ai_reason, detail_pending FROM notices WHERE url LIKE '%/14.htm' OR url LIKE '%/15.htm'"
                    ).fetchall()
                    for row in dead_rows:
                        self.assertEqual((0, "原文不存在或已删除", 0), (row["is_notice"], row["ai_reason"], row["detail_pending"]))


if __name__ == "__main__":
    unittest.main()
