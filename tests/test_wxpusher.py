from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from smzdm_monitor.models import Deal, MonitorConfig
from smzdm_monitor.wxpusher import (
    WxPusherClient,
    format_digest_html,
    format_high_priority_html,
)


class TestWxPusher(unittest.TestCase):
    def test_html_formatting_escapes_and_includes_badges(self) -> None:
        deal = Deal(
            article_id="777",
            title='测试<script>alert(1)</script>耳机',
            price_text="¥599",
            price_value=599.0,
            mall="京东自营",
            normalized_mall="京东",
            category="电脑数码",
            raw_category="电脑数码",
            url="https://www.smzdm.com/p/777/",
            image_url="https://img.smzdm.com/777.jpg",
            worthy=80,
            unworthy=4,
            comments=22,
            matched_rules=["耳机 (400-800元)"],
            is_price_drop=True,
            previous_price=699.0,
            merged_count=3,
            threshold_tags=["⚠️ 需领券"],
        )
        cfg = MonitorConfig(promo_strict_mode=True)
        html_doc = format_digest_html(
            [deal],
            title="🌅 早报",
            subtitle="测试副标题",
            is_morning=True,
            config=cfg,
            expired_filtered=2,
        )
        self.assertNotIn("<script>", html_doc)
        self.assertIn("&lt;script&gt;", html_doc)
        self.assertIn("https://img.smzdm.com/777.jpg", html_doc)
        self.assertIn("原¥699大降价", html_doc)
        self.assertIn("多人爆料(3条)", html_doc)
        self.assertIn("⚠️ 需领券", html_doc)
        self.assertIn("已自动剔除 2 条已过期/售罄夜间好价", html_doc)
        self.assertIn("大促严选模式", html_doc)

        alert_html = format_high_priority_html(deal, "2026-12-08 14:00")
        self.assertIn("自定义商品命中", alert_html)

        evening_html = format_digest_html(
            [deal],
            title="🌙 今晚复盘：¥599 测试耳机",
            subtitle="12月10日 21:00 今日精选 Top 1",
            is_evening=True,
            config=cfg,
            expired_filtered=3,
        )
        self.assertIn("#f9f0ff", evening_html)
        self.assertIn("复盘前校验已自动剔除 3 条今日已过期/售罄好价", evening_html)

    def test_send_html_payload_and_summary_truncation(self) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"code": 1000, "msg": "处理成功"},
        )
        client = WxPusherClient(app_token="AT_test", uids=["UID_1", "UID_2"], session=session)
        long_summary = "🔥 " + "超长标题" * 40
        ok = client.send_html(long_summary, "<p>hello</p>", url="https://www.smzdm.com/p/1/")
        self.assertTrue(ok)
        call_kwargs = session.post.call_args.kwargs
        payload = call_kwargs["json"]
        self.assertEqual(payload["contentType"], 2)
        self.assertEqual(payload["appToken"], "AT_test")
        self.assertEqual(payload["uids"], ["UID_1", "UID_2"])
        self.assertLessEqual(len(payload["summary"]), 96)

    def test_send_html_raises_when_all_uids_fail_inner_status(self) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "code": 1000,
                "msg": "处理成功",
                "data": [{"uid": "UID_1", "code": 1003, "status": "用户未关注应用"}],
            },
        )
        client = WxPusherClient(app_token="AT_test", uids=["UID_1"], session=session)
        with self.assertRaises(RuntimeError):
            client.send_html("test", "<p>hello</p>")


if __name__ == "__main__":
    unittest.main()
