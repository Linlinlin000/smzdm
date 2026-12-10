from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from smzdm_monitor.models import Deal
from smzdm_monitor.scraper import SmzdmScraper, parse_json_item, parse_rss_xml, parse_search_html


class TestScraper(unittest.TestCase):
    def test_parse_json_item_and_skip_sold_out(self) -> None:
        raw = {
            "article_id": "123456",
            "article_title": "Apple AirPods 4 降噪耳机 历史低价",
            "article_price": "879元包邮",
            "article_mall": "京东自营",
            "article_worthy": "88",
            "article_unworthy": "6",
            "article_comment": "45",
            "article_collection": "120",
            "article_pic": "//qny.smzdm.com/test.jpg",
            "article_url": "//www.smzdm.com/p/123456/",
            "top_category": "电脑数码",
            "article_is_sold_out": 0,
            "article_is_timeout": 0,
        }
        deal = parse_json_item(raw)
        assert deal is not None
        self.assertEqual(deal.article_id, "123456")
        self.assertEqual(deal.price_value, 879.0)
        self.assertEqual(deal.normalized_mall, "京东")
        self.assertEqual(deal.image_url, "https://qny.smzdm.com/test.jpg")
        self.assertEqual(deal.url, "https://www.smzdm.com/p/123456/")
        self.assertIn("历史低价", deal.official_tags)

        sold_out = dict(raw, article_is_sold_out=1)
        self.assertIsNone(parse_json_item(sold_out))

    def test_parse_faxian_schema_rating_pic_and_out_flags(self) -> None:
        raw_faxian = {
            "article_id": 187474660,
            "article_title": "京觅 德昌奶油草莓2.4斤",
            "article_price": "43.99元",
            "article_mall": "京东",
            "article_rating": "1.2k",
            "article_comment": 106,
            "article_collection": 78,
            "article_pic_url": "https://y.zdmimg.com/test.jpg",
            "article_url": "https://www.smzdm.com/p/187474660/",
            "article_top_category": "食品生鲜",
            "is_out": 0,
            "is_timeout": 0,
        }
        deal = parse_json_item(raw_faxian)
        assert deal is not None
        self.assertEqual(deal.worthy, 1200)
        self.assertEqual(deal.comments, 106)
        self.assertEqual(deal.image_url, "https://y.zdmimg.com/test.jpg")
        self.assertIsNone(parse_json_item(dict(raw_faxian, is_out=1)))
        self.assertIsNone(parse_json_item(dict(raw_faxian, is_timeout=1)))

    def test_parse_wxapp_string_soldout_and_category_list(self) -> None:
        raw_wxapp = {
            "article_id": "187445557",
            "article_title": "京东京造 Z9Pro三代人体工学椅",
            "article_price": "719元",
            "article_mall": "京东",
            "article_worthy": "29",
            "article_unworthy": "3",
            "article_comment": "27",
            "article_collection": "58",
            "article_pic": "https://y.zdmimg.com/chair.jpg",
            "article_url": "https://www.smzdm.com/p/187445557/",
            "article_category": [{"title": "家居家装"}, {"title": "家具"}],
            "article_is_sold_out": "",
            "article_is_timeout": "",
        }
        deal = parse_json_item(raw_wxapp)
        assert deal is not None
        self.assertEqual(deal.category, "家居家装")
        self.assertEqual(deal.worthy, 29)
        self.assertEqual(deal.unworthy, 3)
        self.assertEqual(deal.comments, 27)
        self.assertIsNone(parse_json_item(dict(raw_wxapp, article_is_sold_out="is_sold_out")))
        self.assertIsNone(parse_json_item(dict(raw_wxapp, article_is_timeout="is_timeout")))
        self.assertIsNone(parse_json_item(dict(raw_wxapp, article_price="过期 | 719元")))

    def test_parse_rss_fallback(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>雀巢 精品咖啡豆 500g ¥39.9</title>
            <link>https://www.smzdm.com/p/998877/</link>
            <description><![CDATA[<img src="https://img.smzdm.com/a.jpg"/>好价推荐]]></description>
          </item>
        </channel></rss>"""
        deals = parse_rss_xml(xml)
        self.assertEqual(len(deals), 1)
        self.assertEqual(deals[0].article_id, "998877")
        self.assertEqual(deals[0].price_value, 39.9)
        self.assertEqual(deals[0].category, "食品生鲜")
        self.assertEqual(deals[0].image_url, "https://img.smzdm.com/a.jpg")

    def test_parse_search_html_fallback(self) -> None:
        html = """
        <ul>
          <li class="feed-row-wide">
            <h5 class="feed-block-title"><a href="https://www.smzdm.com/p/556677/">致态 2TB SSD</a></h5>
            <div class="z-highlight">549元</div>
            <img data-original="//img.smzdm.com/ssd.jpg" />
            <div class="feed-block-extras"><span>京东</span></div>
            <a data-type="worthy"><span>42</span></a>
            <a data-type="unworthy"><span>2</span></a>
            <a class="feed-btn-comment">18</a>
          </li>
          <li class="feed-row-wide">
            <h5 class="feed-block-title"><a href="https://www.smzdm.com/p/556678/">已过期商品</a></h5>
            <span class="sold-out">已售罄</span>
          </li>
        </ul>
        """
        deals = parse_search_html(html, query="固态硬盘")
        self.assertEqual(len(deals), 1)
        self.assertEqual(deals[0].article_id, "556677")
        self.assertEqual(deals[0].price_value, 549.0)
        self.assertEqual(deals[0].worthy, 42)
        self.assertEqual(deals[0].comments, 18)

    def test_morning_availability_checker(self) -> None:
        session = MagicMock()
        resp_ok = MagicMock(status_code=200, text="<html><body>正常在售商品详情</body></html>")
        resp_expired = MagicMock(status_code=200, text='<html><span class="sold-out">已售罄</span></html>')
        resp_blocked = MagicMock(status_code=403, text="Forbidden")
        session.get.side_effect = [resp_ok, resp_expired, resp_blocked]

        scraper = SmzdmScraper(session=session, delay_seconds=0)
        d1 = Deal("1", "商品1", "¥10", 10.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/1/")
        d2 = Deal("2", "商品2", "¥20", 20.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/2/")
        d3 = Deal("3", "商品3", "¥30", 30.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/3/")

        valid, expired = scraper.filter_available_deals([d1, d2, d3])
        self.assertEqual(expired, 1)
        self.assertEqual([d.article_id for d in valid], ["1", "3"])

    def test_morning_availability_uses_api_expired_ids_and_short_circuits_on_waf(self) -> None:
        session = MagicMock()
        resp_waf = MagicMock(status_code=200, text="<script>var seqid='xxx__captcha'</script>", headers={"X-WAF-UUID": "1"})
        session.get.return_value = resp_waf

        scraper = SmzdmScraper(session=session, delay_seconds=0)
        scraper.last_expired_ids.add("10")
        d1 = Deal("10", "夜间售罄商品", "¥10", 10.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/10/")
        d2 = Deal("20", "在售商品A", "¥20", 20.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/20/")
        d3 = Deal("30", "在售商品B", "¥30", 30.0, "京东", "京东", "日用百货", "", "https://www.smzdm.com/p/30/")

        valid, expired = scraper.filter_available_deals([d1, d2, d3])
        self.assertEqual(expired, 1)
        self.assertEqual([d.article_id for d in valid], ["20", "30"])
        # Stopped hitting detail pages immediately after first WAF response
        self.assertEqual(session.get.call_count, 1)

    def test_fetch_keyword_market_ref_computes_30d_min_and_median(self) -> None:
        from smzdm_monitor.config_parser import parse_keyword_rule

        rule, _ = parse_keyword_rule("- 智能门锁 -配件 | 300-450")
        assert rule is not None
        now_ts = 1_796_800_000

        scraper = SmzdmScraper(delay_seconds=0)
        hist = [
            Deal("1", "鹿客 智能门锁", "¥399", 399.0, "京东", "京东", "家居家装", "", "https://www.smzdm.com/p/1/", pub_timestamp=now_ts - 5 * 86400),
            Deal("2", "小米 智能门锁", "¥369", 369.0, "京东", "京东", "家居家装", "", "https://www.smzdm.com/p/2/", pub_timestamp=now_ts - 10 * 86400),
            Deal("3", "智能门锁 配件电池", "¥320", 320.0, "京东", "京东", "家居家装", "", "https://www.smzdm.com/p/3/", pub_timestamp=now_ts - 2 * 86400),  # excluded
            Deal("4", "凯迪仕 智能门锁", "¥429", 429.0, "京东", "京东", "家居家装", "", "https://www.smzdm.com/p/4/", pub_timestamp=now_ts - 12 * 86400),
        ]
        scraper.fetch_wxapp_list = MagicMock(return_value=hist)

        cur = Deal("9", "德施曼 智能门锁", "¥349", 349.0, "京东", "京东", "家居家装", "", "https://www.smzdm.com/p/9/")
        ref = scraper.fetch_keyword_market_ref(cur, rule, now_ts=now_ts)
        self.assertIn("最低¥369", ref)
        self.assertIn("中位¥399", ref)
        self.assertIn("追平/刷新近30天同类最低", ref)


if __name__ == "__main__":
    unittest.main()
