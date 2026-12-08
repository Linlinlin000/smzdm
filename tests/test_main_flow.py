from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from smzdm_monitor.config_parser import parse_keyword_rule
from smzdm_monitor.main import CST, determine_run_mode, run_monitor
from smzdm_monitor.models import Deal, MonitorConfig
from smzdm_monitor.scraper import SmzdmScraper
from smzdm_monitor.state import StateStore
from smzdm_monitor.wxpusher import WxPusherClient


def _deal(aid: str, title: str, price: float, worthy: int = 50, unworthy: int = 2) -> Deal:
    return Deal(
        article_id=aid,
        title=title,
        price_text=f"¥{price:g}",
        price_value=price,
        mall="京东",
        normalized_mall="京东",
        category="电脑数码",
        raw_category="电脑数码",
        url=f"https://www.smzdm.com/p/{aid}/",
        worthy=worthy,
        unworthy=unworthy,
        comments=20,
    )


class TestMainFlow(unittest.TestCase):
    def test_determine_run_mode_all_day_schedule(self) -> None:
        cfg = MonitorConfig(quiet_start=(0, 0), quiet_end=(8, 0))

        # 23:55 enters quiet mode for 00:00-08:00
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 8, 23, 55, tzinfo=CST), cfg, ""),
            "quiet",
        )
        # 02:55 is quiet
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 2, 55, tzinfo=CST), cfg, ""),
            "quiet",
        )
        # 07:55 triggers 08:00 morning digest
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 7, 55, tzinfo=CST), cfg, "2026-12-08"),
            "morning",
        )
        # If morning digest already sent today, 08:15 falls back to normal
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 8, 15, tzinfo=CST), cfg, "2026-12-09"),
            "normal",
        )
        # 14:55 is normal
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 14, 55, tzinfo=CST), cfg, "2026-12-09"),
            "normal",
        )

    def test_night_quiet_then_morning_digest_with_expiry_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- AirPods | 500-900")
            assert rule is not None
            cfg = MonitorConfig(categories=["电脑数码"], keyword_rules=[rule])

            scraper = MagicMock(spec=SmzdmScraper)
            scraper._merge_raw_deal = SmzdmScraper._merge_raw_deal

            # Night run at 02:55 CST: buffers 2 deals, sends 0 notifications
            night_d1 = _deal("n1", "Apple AirPods 4 降噪版", 849.0)
            night_d2 = _deal("n2", "夜里抢光的神价机械键盘", 199.0)
            scraper.fetch_site_deals.return_value = ([night_d1, night_d2], [])
            scraper.fetch_keyword_deals.return_value = ([], [])

            pusher = MagicMock(spec=WxPusherClient)
            receipt_night, pushed_night = run_monitor(
                cfg,
                scraper,
                state,
                pusher,
                now_cst=datetime(2026, 12, 9, 2, 55, tzinfo=CST),
            )
            self.assertEqual(pushed_night, 0)
            self.assertEqual(len(state.night_buffer), 2)
            pusher.send_html.assert_not_called()
            self.assertIn("夜间静默", receipt_night)

            # Morning run at 07:55 CST: night_d2 expired, night_d1 valid + 1 fresh deal
            fresh_d3 = _deal("m1", "早上新款致态 2TB 固态硬盘", 559.0)
            scraper.fetch_site_deals.return_value = ([fresh_d3], [])
            scraper.filter_available_deals.return_value = ([night_d1], 1)

            receipt_morning, pushed_morning = run_monitor(
                cfg,
                scraper,
                state,
                pusher,
                now_cst=datetime(2026, 12, 9, 7, 55, tzinfo=CST),
            )
            self.assertEqual(pushed_morning, 2)
            self.assertEqual(len(state.night_buffer), 0)
            self.assertEqual(state.last_morning_report_date, "2026-12-09")
            self.assertEqual(pusher.send_html.call_count, 1)
            sent_html = pusher.send_html.call_args.kwargs["html_content"]
            self.assertIn("AirPods 4", sent_html)
            self.assertIn("致态 2TB", sent_html)
            self.assertNotIn("抢光的神价机械键盘", sent_html)
            self.assertIn("08:00早报", receipt_morning)

    def test_consecutive_three_failures_triggers_alert_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(categories=["电脑数码"])
            scraper = MagicMock(spec=SmzdmScraper)
            scraper.fetch_site_deals.return_value = ([], ["faxian: timeout"])
            pusher = MagicMock(spec=WxPusherClient)

            now = datetime(2026, 12, 9, 12, 55, tzinfo=CST)
            # Failures 1 & 2 -> silent
            run_monitor(cfg, scraper, state, pusher, now_cst=now)
            run_monitor(cfg, scraper, state, pusher, now_cst=now)
            self.assertEqual(state.consecutive_failures, 2)
            pusher.send_html.assert_not_called()

            # Failure 3 -> sends 1 alert
            run_monitor(cfg, scraper, state, pusher, now_cst=now)
            self.assertEqual(state.consecutive_failures, 3)
            self.assertEqual(pusher.send_html.call_count, 1)
            self.assertIn("连续 3 次抓取失败", pusher.send_html.call_args.kwargs["summary"])

            # Failure 4 -> no spam
            run_monitor(cfg, scraper, state, pusher, now_cst=now)
            self.assertEqual(pusher.send_html.call_count, 1)

    def test_normal_hourly_dual_track_push_and_state_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- AirPods | 500-900")
            assert rule is not None
            cfg = MonitorConfig(categories=["电脑数码"], keyword_rules=[rule])

            scraper = MagicMock(spec=SmzdmScraper)
            scraper._merge_raw_deal = SmzdmScraper._merge_raw_deal
            d_kw = _deal("k1", "Apple AirPods 4 主动降噪耳机", 859.0, worthy=30, unworthy=1)
            d_reg = _deal("r1", "罗技 MX Master 3S 无线鼠标", 499.0, worthy=25, unworthy=2)
            scraper.fetch_site_deals.return_value = ([d_reg], [])
            scraper.fetch_keyword_deals.return_value = ([d_kw], [])

            pusher = MagicMock(spec=WxPusherClient)
            now = datetime(2026, 12, 9, 14, 55, tzinfo=CST)
            receipt, pushed = run_monitor(cfg, scraper, state, pusher, now_cst=now)

            self.assertEqual(pushed, 2)
            # 1 standalone high-priority alert (AirPods) + 1 combined hourly digest = 2 WxPusher calls
            self.assertEqual(pusher.send_html.call_count, 2)
            self.assertIn("关键词命中", pusher.send_html.call_args_list[0].kwargs["summary"])
            self.assertIn("好价汇总", pusher.send_html.call_args_list[1].kwargs["summary"])
            self.assertIn("常规每小时", receipt)
            self.assertIn("k1", state.seen_deals)
            self.assertIn("r1", state.seen_deals)


if __name__ == "__main__":
    unittest.main()
