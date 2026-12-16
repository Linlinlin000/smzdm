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

        # 23:50 is still active 10-min normal mode
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 8, 23, 50, tzinfo=CST), cfg, "2026-12-08"),
            "normal",
        )
        # 00:00 enters quiet mode for 00:00-08:00
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 0, 0, tzinfo=CST), cfg, "2026-12-08"),
            "quiet",
        )
        # 07:00 is quiet
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 7, 0, tzinfo=CST), cfg, "2026-12-08"),
            "quiet",
        )
        # 08:00 triggers morning digest
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 8, 0, tzinfo=CST), cfg, "2026-12-08"),
            "morning",
        )
        # 08:10 is normal 10-min fast mode
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 8, 10, tzinfo=CST), cfg, "2026-12-09"),
            "normal",
        )
        # 14:30 is normal
        self.assertEqual(
            determine_run_mode(datetime(2026, 12, 9, 14, 30, tzinfo=CST), cfg, "2026-12-09"),
            "normal",
        )
        # 21:00 triggers evening recap once per day
        self.assertEqual(
            determine_run_mode(
                datetime(2026, 12, 9, 21, 0, tzinfo=CST),
                cfg,
                "2026-12-09",
                last_evening_report_date="2026-12-08",
            ),
            "evening",
        )
        # 21:10 after evening recap already ran today returns to normal
        self.assertEqual(
            determine_run_mode(
                datetime(2026, 12, 9, 21, 10, tzinfo=CST),
                cfg,
                "2026-12-09",
                last_evening_report_date="2026-12-09",
            ),
            "normal",
        )
        # 21:10 catch-up if 21:00 was missed
        self.assertEqual(
            determine_run_mode(
                datetime(2026, 12, 9, 21, 10, tzinfo=CST),
                cfg,
                "2026-12-09",
                last_evening_report_date="2026-12-08",
            ),
            "evening",
        )
        # Evening recap disabled when evening_recap_time is None
        cfg_no_ev = MonitorConfig(quiet_start=(0, 0), quiet_end=(8, 0), evening_recap_time=None)
        self.assertEqual(
            determine_run_mode(
                datetime(2026, 12, 9, 21, 0, tzinfo=CST),
                cfg_no_ev,
                "2026-12-09",
            ),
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

    def test_normal_10min_realtime_push_and_url_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- AirPods | 500-900")
            assert rule is not None
            cfg = MonitorConfig(categories=["电脑数码"], keyword_rules=[rule], min_comment_count=15)

            scraper = MagicMock(spec=SmzdmScraper)
            scraper._merge_raw_deal = SmzdmScraper._merge_raw_deal
            d_kw = _deal("k1", "Apple AirPods 4 主动降噪耳机", 859.0, worthy=6, unworthy=1)
            d_kw.comments = 2  # Custom keyword hits push with >=5 worthy & >=75% rate even if <25 comments
            d_hot = _deal("r1", "罗技 MX Master 3S 无线鼠标", 499.0, worthy=18, unworthy=1)
            d_hot.comments = 18  # Big-ticket >=300 passes with >=12 comments / >=15 worthy & >=85% rate
            scraper.fetch_site_deals.return_value = ([d_hot], [])
            scraper.fetch_keyword_deals.return_value = ([d_kw], [])

            pusher = MagicMock(spec=WxPusherClient)
            now = datetime(2026, 12, 9, 14, 30, tzinfo=CST)
            receipt, pushed = run_monitor(cfg, scraper, state, pusher, now_cst=now)

            self.assertEqual(pushed, 2)
            # Single clean combined real-time fast-alert card with concrete product names in title
            self.assertEqual(pusher.send_html.call_count, 1)
            sent_summary = pusher.send_html.call_args.kwargs["summary"]
            self.assertIn("AirPods 4", sent_summary)
            self.assertIn("罗技 MX Master 3S", sent_summary)
            self.assertNotIn("什么值得买热评好价", sent_summary)
            self.assertIn("10分钟实时", receipt)
            self.assertIn("k1", state.seen_deals)
            self.assertIn("r1", state.seen_deals)
            self.assertIn("https://www.smzdm.com/p/k1", state.seen_urls)

            # Second run 10 minutes later with same URLs -> 0 pushed (silent)
            receipt2, pushed2 = run_monitor(
                cfg, scraper, state, pusher, now_cst=datetime(2026, 12, 9, 14, 40, tzinfo=CST)
            )
            self.assertEqual(pushed2, 0)
            self.assertEqual(pusher.send_html.call_count, 1)

    def test_evening_2100_recap_merges_daytime_pool_and_filters_expired_and_yesterday(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = StateStore(state_path)
            rule, _ = parse_keyword_rule("- Mac mini M6 | 2000-4300")
            assert rule is not None
            cfg = MonitorConfig(
                categories=["电脑数码"],
                keyword_rules=[rule],
                min_comment_count=15,
                evening_recap_time=(21, 0),
                evening_recap_limit=10,
            )

            scraper = MagicMock(spec=SmzdmScraper)
            scraper._merge_raw_deal = SmzdmScraper._merge_raw_deal
            scraper.last_expired_ids = set()
            scraper.fetch_keyword_market_ref.return_value = ""
            pusher = MagicMock(spec=WxPusherClient)

            # 14:00 daytime normal run: pushes 2 deals -> both enter daily_recap_pool
            day_ts = int(datetime(2026, 12, 10, 13, 30, tzinfo=CST).timestamp())
            d_kw = _deal("kw1", "Apple Mac mini M6 16G 256G", 4199.0, worthy=8, unworthy=0)
            d_kw.comments = 3
            d_kw.pub_timestamp = day_ts
            d_expired = _deal("exp1", "下午抢光的超值机械键盘", 199.0, worthy=40, unworthy=2)
            d_expired.comments = 25
            d_expired.pub_timestamp = day_ts

            scraper.fetch_site_deals.return_value = ([d_expired], [])
            scraper.fetch_keyword_deals.return_value = ([d_kw], [])

            _, pushed_day = run_monitor(
                cfg, scraper, state, pusher, now_cst=datetime(2026, 12, 10, 14, 0, tzinfo=CST)
            )
            self.assertEqual(pushed_day, 2)
            self.assertEqual(len(state.daily_recap_pool), 2)
            state.save(now_ts=int(datetime(2026, 12, 10, 14, 0, tzinfo=CST).timestamp()))

            # Reload state from disk to confirm daily_recap_pool persistence
            reloaded = StateStore(state_path)
            reloaded.load()
            self.assertEqual(len(reloaded.daily_recap_pool), 2)
            self.assertEqual(reloaded.daily_recap_date, "2026-12-10")

            # 21:00 evening recap run:
            # - d_kw is still valid (verified by filter_available_deals)
            # - d_expired is expired (dropped by filter_available_deals)
            # - d_live_today is a hot deal active at 21:00 (not yet pushed earlier)
            # - d_yesterday was posted yesterday 22:00 -> must be excluded from today's recap
            today_evening_ts = int(datetime(2026, 12, 10, 19, 30, tzinfo=CST).timestamp())
            yesterday_ts = int(datetime(2026, 12, 9, 22, 0, tzinfo=CST).timestamp())

            d_live_today = _deal("live1", "致态 TiPlus7100 2TB 固态硬盘", 699.0, worthy=90, unworthy=3)
            d_live_today.comments = 38
            d_live_today.pub_timestamp = today_evening_ts

            d_yesterday = _deal("old1", "昨晚发布的旧优惠耳机", 299.0, worthy=120, unworthy=2)
            d_yesterday.comments = 50
            d_yesterday.pub_timestamp = yesterday_ts

            scraper.fetch_site_deals.return_value = ([d_live_today, d_yesterday], [])
            scraper.fetch_keyword_deals.return_value = ([], [])
            scraper.filter_available_deals.return_value = ([d_kw], 1)

            receipt_ev, pushed_ev = run_monitor(
                cfg,
                scraper,
                reloaded,
                pusher,
                now_cst=datetime(2026, 12, 10, 21, 0, tzinfo=CST),
            )
            self.assertEqual(pushed_ev, 2)
            self.assertEqual(reloaded.last_evening_report_date, "2026-12-10")
            self.assertEqual(len(reloaded.daily_recap_pool), 0)
            self.assertIn("21:00复盘", receipt_ev)

            last_call = pusher.send_html.call_args.kwargs
            self.assertTrue(last_call["summary"].startswith("🌙 今晚复盘："))
            self.assertIn("Mac mini M6", last_call["summary"])
            self.assertIn("致态 TiPlus7100", last_call["html_content"])
            self.assertNotIn("下午抢光的超值机械键盘", last_call["html_content"])
            self.assertNotIn("昨晚发布的旧优惠耳机", last_call["html_content"])
            self.assertIn("复盘前校验已自动剔除 1 条今日已过期/售罄好价", last_call["html_content"])
            # Newly surfaced deal live1 is marked pushed so 21:10 won't re-push it
            self.assertIn("live1", reloaded.seen_deals)

            # 21:10 normal run with same d_live_today -> silent (no duplicate!)
            prev_calls = pusher.send_html.call_count
            _, pushed_2110 = run_monitor(
                cfg,
                scraper,
                reloaded,
                pusher,
                now_cst=datetime(2026, 12, 10, 21, 10, tzinfo=CST),
            )
            self.assertEqual(pushed_2110, 0)
            self.assertEqual(pusher.send_html.call_count, prev_calls)


if __name__ == "__main__":
    unittest.main()
