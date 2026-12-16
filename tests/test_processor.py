from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from smzdm_monitor.categories import extract_threshold_tags, normalize_mall, parse_price_value
from smzdm_monitor.config_parser import parse_keyword_rule
from smzdm_monitor.models import Deal, MonitorConfig
from smzdm_monitor.processor import match_keyword_rule, merge_similar_deals, process_deals
from smzdm_monitor.state import StateStore


def _make_deal(
    article_id: str,
    title: str,
    price: float,
    category: str = "电脑数码",
    mall: str = "京东自营",
    worthy: int = 40,
    unworthy: int = 4,
    comments: int = 20,
    official_tags=None,
) -> Deal:
    return Deal(
        article_id=article_id,
        title=title,
        price_text=f"¥{price:g}",
        price_value=price,
        mall=mall,
        normalized_mall=normalize_mall(mall),
        category=category,
        raw_category=category,
        url=f"https://www.smzdm.com/p/{article_id}/",
        worthy=worthy,
        unworthy=unworthy,
        comments=comments,
        official_tags=list(official_tags or []),
        threshold_tags=extract_threshold_tags(title, f"¥{price:g}"),
    )


class TestProcessor(unittest.TestCase):
    def test_price_range_blocks_cheap_accessories(self) -> None:
        rule, _ = parse_keyword_rule("- AirPods | 500-900")
        assert rule is not None

        case_deal = _make_deal("1", "AirPods 4 液态硅胶保护壳 防摔套", 19.9)
        earbuds_deal = _make_deal("2", "Apple AirPods 4 主动降噪版无线耳机", 849.0)
        too_expensive = _make_deal("3", "Apple AirPods Pro 2 无线耳机", 1399.0)

        self.assertFalse(match_keyword_rule(case_deal, rule))
        self.assertTrue(match_keyword_rule(earbuds_deal, rule))
        self.assertFalse(match_keyword_rule(too_expensive, rule))

    def test_or_branch_and_exclude_terms(self) -> None:
        rule, _ = parse_keyword_rule("- MacBook M3 / MacBook M4 -二手 -官翻 | 5000-7500")
        assert rule is not None

        good = _make_deal("1", "Apple MacBook Air M4 16G 256G 笔记本", 6499.0)
        used = _make_deal("2", "二手 99新 MacBook Air M3 16G", 5599.0)
        self.assertTrue(match_keyword_rule(good, rule))
        self.assertFalse(match_keyword_rule(used, rule))

    def test_strict_id_and_url_dedup_within_14_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(categories=["电脑数码"])
            now_ts = 1_700_000_000

            d1 = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 649.0)
            state.mark_pushed([d1], now_ts=now_ts)

            # Same article_id within 14 days with small drop (<10% and <50 RMB) -> strictly skipped
            d1_small_drop = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 619.0)
            res_same_id = process_deals([d1_small_drop], cfg, state, now_ts=now_ts + 3600)
            self.assertEqual(len(res_same_id.digest_deals), 0)
            self.assertEqual(res_same_id.stats.duplicate_filtered, 1)

            # Same article_id with BIG price drop (>= 10% or >= 50 RMB) -> re-pushed as price drop!
            d1_big_drop = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 549.0)
            res_big_drop = process_deals([d1_big_drop], cfg, state, now_ts=now_ts + 3600)
            self.assertEqual(len(res_big_drop.digest_deals), 1)
            self.assertTrue(res_big_drop.digest_deals[0].is_price_drop)
            self.assertEqual(res_big_drop.digest_deals[0].previous_price, 649.0)

            # Different article_id pointing to the same normalized URL (same price) -> strictly skipped!
            d_same_url = _make_deal("9999", "致态 TiPlus7100 2TB 固态硬盘", 649.0)
            d_same_url.url = "https://www.smzdm.com/p/1001/?from=app_share#top"
            res_same_url = process_deals([d_same_url], cfg, state, now_ts=now_ts + 7200)
            self.assertEqual(len(res_same_url.digest_deals), 0)
            self.assertEqual(res_same_url.stats.duplicate_filtered, 1)

            # After 14 days -> allowed again
            d1_after_14d = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 649.0)
            res_after = process_deals([d1_after_14d], cfg, state, now_ts=now_ts + 15 * 86400)
            self.assertEqual(len(res_after.digest_deals), 1)

    def test_similar_deal_merge_keeps_lower_price(self) -> None:
        d_high = _make_deal("201", "京东自营 致态 TiPlus7100 2TB NVMe 固态硬盘 券后价", 629.0, worthy=80)
        d_low = _make_deal("202", "百亿补贴 致态 TiPlus7100 2TB NVMe 固态硬盘 包邮", 579.0, worthy=40)
        d_other = _make_deal("203", "致态 TiPlus7100 4TB NVMe 固态硬盘", 1299.0, worthy=50)

        merged, merged_away = merge_similar_deals([d_high, d_low, d_other])
        self.assertEqual(merged_away, 1)
        self.assertEqual(len(merged), 2)
        ssd_2tb = next(d for d in merged if d.article_id == "202")
        self.assertEqual(ssd_2tb.merged_count, 2)
        self.assertEqual(ssd_2tb.price_value, 579.0)

    def test_promo_strict_mode_and_platform_and_blocklist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(
                promo_strict_mode=True,
                categories=["电脑数码"],
                platforms=["京东"],
                block_words=["二手"],
            )
            deals = [
                _make_deal("1", "普通好价键盘", 199.0, mall="京东", worthy=15, unworthy=3, comments=18),  # fails strict 88%/30
                _make_deal("2", "大促神价键盘", 199.0, mall="京东", worthy=160, unworthy=5, comments=40),  # passes strict + super deal
                _make_deal("3", "大促神价键盘 拼多多", 189.0, mall="拼多多百亿补贴", worthy=190, unworthy=2, comments=40),  # wrong platform
                _make_deal("4", "二手大促神价键盘", 149.0, mall="京东", worthy=190, unworthy=2, comments=40),  # blocked
            ]
            res = process_deals(deals, cfg, state)
            self.assertEqual([d.article_id for d in res.digest_deals], ["2"])
            self.assertEqual([d.article_id for d in res.high_priority_deals], ["2"])

    def test_comment_worthy_and_rate_standard_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(
                categories=["电脑数码"],
                min_worthy_rate=82.0,
                min_worthy_count=15,
                min_comment_count=25,
                min_price_hard_floor=20.0,
            )
            deals = [
                _make_deal("c0", "0评0值精选冷门货", 99.0, worthy=0, unworthy=0, comments=0, official_tags=["精选"]),
                _make_deal("c1", "评论不足25条", 99.0, worthy=20, unworthy=1, comments=24),
                _make_deal("c2", "值数不足15条", 99.0, worthy=14, unworthy=1, comments=30),
                _make_deal("c3", "评论值数够但值率不足82%", 99.0, worthy=20, unworthy=8, comments=30),
                _make_deal("c4", "评论>=25且值数>=15且值率>=82%", 199.0, worthy=18, unworthy=2, comments=26),
            ]
            res = process_deals(deals, cfg, state)
            self.assertEqual([d.article_id for d in res.digest_deals], ["c4"])

    def test_custom_rule_balanced_reputation_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- 浴霸 | 200-300")
            assert rule is not None
            cfg = MonitorConfig(
                categories=["家居家装"],
                keyword_rules=[rule],
                custom_min_worthy_rate=75.0,
                custom_min_worthy_count=5,
                custom_min_comment_count=5,
                min_price_hard_floor=20.0,
            )
            deals = [
                _make_deal("k0", "0互动水贴风暖浴霸", 259.0, category="家居家装", worthy=0, unworthy=0, comments=0),
                _make_deal("k1", "互动太少风暖浴霸", 259.0, category="家居家装", worthy=3, unworthy=0, comments=2),
                _make_deal("k2", "差评风暖浴霸", 259.0, category="家居家装", worthy=5, unworthy=5, comments=12),
                _make_deal("k3", "奥普 暖风机风暖浴霸 QDP6020", 249.0, category="家居家装", worthy=6, unworthy=1, comments=2),
                _make_deal("k4", "松下 集成吊顶风暖浴霸 FV-JDBN", 269.0, category="家居家装", worthy=4, unworthy=1, comments=6),
            ]
            res = process_deals(deals, cfg, state)
            self.assertEqual(sorted(d.article_id for d in res.digest_deals), ["k3", "k4"])

    def test_fast_lane_and_big_ticket_tiered_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(categories=["家用电器", "电脑数码"])
            d_fast = _make_deal("f1", "酷态科 65W 氮化镓充电器", 49.9, category="电脑数码", worthy=45, unworthy=3, comments=8)
            d_old_fast = _make_deal("f0", "不够新快车道的充电器", 49.9, category="电脑数码", worthy=28, unworthy=2, comments=8)
            d_big = _make_deal("b1", "科沃斯 扫地机器人 X8", 2999.0, category="家用电器", worthy=16, unworthy=2, comments=9)
            d_big_low = _make_deal("b0", "大件但值率不足85%", 2999.0, category="家用电器", worthy=16, unworthy=4, comments=15)
            d_mid_cold = _make_deal("m1", "普通鼠标", 99.0, category="电脑数码", worthy=10, unworthy=1, comments=15)
            d_cheap_fast = _make_deal("cf1", "15元小配件(低于20元硬底线)", 15.0, category="电脑数码", worthy=60, unworthy=1, comments=40)

            res = process_deals([d_fast, d_old_fast, d_big, d_big_low, d_mid_cold, d_cheap_fast], cfg, state)
            ids = [d.article_id for d in res.digest_deals]
            self.assertEqual(sorted(ids), ["b1", "f1"])
            fast_item = next(d for d in res.digest_deals if d.article_id == "f1")
            self.assertTrue(fast_item.is_fast_lane)

    def test_90day_price_history_book_and_unit_price(self) -> None:
        from smzdm_monitor.categories import extract_unit_price_text

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            now_ts = 1_796_800_000
            prev1 = _make_deal("h1", "致态 TiPlus7100 2TB NVMe 固态硬盘", 649.0)
            prev2 = _make_deal("h2", "致态 TiPlus7100 2TB NVMe 固态硬盘", 599.0)
            state.record_price_history([prev1, prev2], now_ts=now_ts - 86400)

            new_low = _make_deal("h3", "致态 TiPlus7100 2TB NVMe 固态硬盘", 529.0)
            badge_low = state.evaluate_price_history(new_low)
            self.assertIn("90天新低", badge_low)
            self.assertIn("599", badge_low)

            expensive = _make_deal("h4", "致态 TiPlus7100 2TB NVMe 固态硬盘", 699.0)
            badge_high = state.evaluate_price_history(expensive)
            self.assertIn("曾低至¥599", badge_high)

        self.assertEqual(extract_unit_price_text("清风 抽纸3层100抽30包整箱", 21.91), "约¥0.73/包")
        self.assertEqual(extract_unit_price_text("京觅 德昌奶油草莓2.4斤", 43.99), "约¥18.33/斤")
        self.assertEqual(extract_unit_price_text("鲜京采 黄花鱼 1700g", 108.0), "约¥31.76/斤")

    def test_low_price_under_10_rmb_stricter_gate_and_hard_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            # Default 20 RMB hard floor blocks all general deals < 20 RMB
            cfg_default = MonitorConfig(categories=["日用百货"])
            deals = [
                _make_deal("lp1", "9.9元普通纸巾", 9.9, category="日用百货", worthy=20, unworthy=1, comments=25),
                _make_deal("lp2", "5.9元差评小零食", 5.9, category="日用百货", worthy=40, unworthy=15, comments=80),
                _make_deal("lp3", "1.9元全网神车抽纸", 1.9, category="日用百货", worthy=95, unworthy=5, comments=90),
                _make_deal("np1", "19.9元低于20元底线", 19.9, category="日用百货", worthy=25, unworthy=1, comments=30),
                _make_deal("np2", "29.9元达标商品", 29.9, category="日用百货", worthy=20, unworthy=1, comments=28),
            ]
            res_default = process_deals(deals, cfg_default, state)
            self.assertEqual([d.article_id for d in res_default.digest_deals], ["np2"])

            # When hard floor is disabled (0), <10 RMB still requires >=60 comments & >=90% worthy rate
            cfg_no_floor = MonitorConfig(
                categories=["日用百货"],
                min_worthy_rate=75.0,
                min_worthy_count=10,
                min_comment_count=15,
                min_price_hard_floor=0.0,
            )
            res_no_floor = process_deals(deals, cfg_no_floor, state)
            self.assertEqual(sorted(d.article_id for d in res_no_floor.digest_deals), ["lp3", "np1", "np2"])

    def test_mac_mini_m6_rule_under_4300(self) -> None:
        rule, err = parse_keyword_rule(
            "- Mac mini M6 / Macmini M6 -扩展坞 -支架 -底座 -防尘 -收纳 -电源线 | 2000-4300"
        )
        self.assertIsNone(err)
        assert rule is not None

        hit1 = _make_deal("m1", "Apple Mac mini 2026款 M6芯片 16G 256G", 4199.0)
        hit2 = _make_deal("m2", "国补 Macmini M6 迷你主机", 3899.0)
        dock = _make_deal("m3", "适用 Mac mini M6 雷电扩展坞底座", 299.0)
        over = _make_deal("m4", "Apple Mac mini M6 24G 512G", 4899.0)

        self.assertTrue(match_keyword_rule(hit1, rule))
        self.assertTrue(match_keyword_rule(hit2, rule))
        self.assertFalse(match_keyword_rule(dock, rule))
        self.assertFalse(match_keyword_rule(over, rule))

    def test_stale_old_deals_rejected_even_when_matching_custom_keyword(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- 餐桌椅 | 500-700")
            assert rule is not None
            cfg = MonitorConfig(categories=["家居家装"], keyword_rules=[rule])
            now_ts = 1_796_746_000

            old_table = _make_deal("old1", "全友 餐桌椅组合 一桌四椅", 599.0, category="家居家装")
            old_table.pub_timestamp = now_ts - 23 * 3600  # 23 hours old (yesterday)
            fresh_table = _make_deal("new1", "全友 餐桌椅组合 一桌四椅", 599.0, category="家居家装")
            fresh_table.pub_timestamp = now_ts - 2 * 3600  # 2 hours old

            res = process_deals([old_table, fresh_table], cfg, state, now_ts=now_ts, max_age_hours=cfg.max_age_hours)
            self.assertEqual(res.stats.stale_filtered, 1)
            self.assertEqual([d.article_id for d in res.digest_deals], ["new1"])

    def test_threshold_tags_and_price_parsing(self) -> None:
        tags = extract_threshold_tags("某零食 拍3件折合19.9元 需凑单 限Plus会员领券 限江浙沪地区")
        self.assertIn("⚠️ 需凑单", tags)
        self.assertIn("⚠️ 需拍多件", tags)
        self.assertIn("⚠️ 限Plus/88VIP", tags)
        self.assertIn("⚠️ 限地区", tags)
        self.assertIn("⚠️ 需领券", tags)
        self.assertEqual(parse_price_value("到手价 549.5元包邮"), 549.5)

    def test_virtual_coupons_routed_to_recharge_category(self) -> None:
        from smzdm_monitor.categories import classify_category

        self.assertEqual(classify_category("食品生鲜", "每日可领：京东外卖 百亿餐补40-20"), "生活充值")
        self.assertEqual(classify_category("日用百货", "京东超市 概率弹窗领0.3元超市卡"), "生活充值")
        self.assertEqual(classify_category("食品生鲜", "京觅 德昌奶油草莓2.4斤"), "食品生鲜")


if __name__ == "__main__":
    unittest.main()
