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

    def test_dedup_and_price_drop_repush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(categories=["电脑数码"])
            now_ts = 1_700_000_000

            d1 = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 649.0)
            state.mark_pushed([d1], now_ts=now_ts)

            # Same price within 72h -> skipped
            d1_same = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 649.0)
            res_same = process_deals([d1_same], cfg, state, now_ts=now_ts + 3600)
            self.assertEqual(len(res_same.digest_deals), 0)
            self.assertEqual(res_same.stats.duplicate_filtered, 1)

            # Significant price drop (>= 5% or >= 10 RMB) -> re-pushed with flag
            d1_drop = _make_deal("1001", "致态 TiPlus7100 2TB 固态硬盘", 599.0)
            res_drop = process_deals([d1_drop], cfg, state, now_ts=now_ts + 3600)
            self.assertEqual(len(res_drop.digest_deals), 1)
            self.assertTrue(res_drop.digest_deals[0].is_price_drop)
            self.assertEqual(res_drop.digest_deals[0].previous_price, 649.0)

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
                _make_deal("1", "普通好价键盘", 199.0, mall="京东", worthy=15, unworthy=3),  # fails strict 88%/30
                _make_deal("2", "大促神价键盘", 199.0, mall="京东", worthy=160, unworthy=5),  # passes strict + super deal
                _make_deal("3", "大促神价键盘 拼多多", 189.0, mall="拼多多百亿补贴", worthy=190, unworthy=2),  # wrong platform
                _make_deal("4", "二手大促神价键盘", 149.0, mall="京东", worthy=190, unworthy=2),  # blocked
            ]
            res = process_deals(deals, cfg, state)
            self.assertEqual([d.article_id for d in res.digest_deals], ["2"])
            self.assertEqual([d.article_id for d in res.high_priority_deals], ["2"])

    def test_zero_comment_or_cold_deals_rejected_even_with_official_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            cfg = MonitorConfig(categories=["电脑数码"], min_worthy_count=10, min_comment_count=5)
            deals = [
                _make_deal("c0", "0评0值精选冷门货", 99.0, worthy=0, unworthy=0, comments=0, official_tags=["精选"]),
                _make_deal("c1", "有值但0评论冷门货", 99.0, worthy=25, unworthy=0, comments=0),
                _make_deal("c2", "有评论但值数太低", 99.0, worthy=3, unworthy=0, comments=20),
                _make_deal("c3", "真正热门高值高评好价", 199.0, worthy=35, unworthy=2, comments=18),
            ]
            res = process_deals(deals, cfg, state)
            self.assertEqual([d.article_id for d in res.digest_deals], ["c3"])

    def test_stale_old_deals_rejected_even_when_matching_custom_keyword(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            rule, _ = parse_keyword_rule("- 餐桌椅 | 500-700")
            assert rule is not None
            cfg = MonitorConfig(categories=["家居家装"], keyword_rules=[rule])
            now_ts = 1_796_746_000

            old_table = _make_deal("old1", "全友 餐桌椅组合 一桌四椅", 599.0, category="家居家装")
            old_table.pub_timestamp = now_ts - 35 * 86400  # 35 days old (e.g. 11-01)
            fresh_table = _make_deal("new1", "全友 餐桌椅组合 一桌四椅", 599.0, category="家居家装")
            fresh_table.pub_timestamp = now_ts - 2 * 3600  # 2 hours old

            res = process_deals([old_table, fresh_table], cfg, state, now_ts=now_ts)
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
