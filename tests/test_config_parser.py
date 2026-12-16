from __future__ import annotations

import unittest
from pathlib import Path

from smzdm_monitor.config_parser import (
    parse_issue_config,
    parse_keyword_rule,
    render_updated_issue_body,
)


class TestConfigParser(unittest.TestCase):
    def test_parse_issue_template_file(self) -> None:
        template_path = Path(__file__).resolve().parent.parent / ".github/ISSUE_TEMPLATE/monitor-config.md"
        body = template_path.read_text(encoding="utf-8")
        cfg = parse_issue_config(body)

        self.assertFalse(cfg.promo_strict_mode)
        self.assertEqual(cfg.categories, ["电脑数码", "家用电器", "食品生鲜", "日用百货"])
        self.assertEqual(cfg.platforms, [])
        self.assertEqual(len(cfg.keyword_rules), 4)
        self.assertEqual(cfg.min_worthy_rate, 82.0)
        self.assertEqual(cfg.min_worthy_count, 15)
        self.assertEqual(cfg.min_comment_count, 25)
        self.assertEqual(cfg.min_price_hard_floor, 20.0)
        self.assertEqual(cfg.custom_min_worthy_rate, 75.0)
        self.assertEqual(cfg.custom_min_worthy_count, 5)
        self.assertEqual(cfg.custom_min_comment_count, 5)
        self.assertEqual(cfg.digest_limit, 12)
        self.assertEqual(cfg.morning_digest_limit, 18)
        self.assertEqual(cfg.evening_recap_time, (21, 0))
        self.assertEqual(cfg.evening_recap_limit, 10)
        self.assertEqual(cfg.quiet_start, (0, 0))
        self.assertEqual(cfg.quiet_end, (8, 0))
        self.assertEqual(cfg.parse_warnings, [])

        # Verify parsed rules
        airpods = cfg.keyword_rules[0]
        self.assertEqual(airpods.min_price, 500.0)
        self.assertEqual(airpods.max_price, 900.0)
        self.assertEqual(airpods.search_queries, ["airpods"])

        ssd = cfg.keyword_rules[1]
        self.assertEqual(ssd.branches[0].include_terms, ["固态硬盘", "2tb"])
        self.assertEqual(ssd.branches[0].exclude_terms, ["二手"])
        self.assertEqual(ssd.min_price, 400.0)
        self.assertEqual(ssd.max_price, 650.0)

        mac = cfg.keyword_rules[2]
        self.assertEqual(len(mac.branches), 2)
        self.assertEqual(mac.search_queries, ["macbook m3", "macbook m4"])

    def test_promo_mode_and_platform_filter_and_warnings(self) -> None:
        md = """
## 模式开关
- [x] 大促严选模式（勾选后提高门槛）

## 监控品类
- [x] 电脑数码
- [x] 不存在的测试品类

## 电商平台筛选
- [x] 京东
- [x] 天猫

## 自定义多商品监控
- Switch -二手 | 1800-1200
- 机械键盘 | 300

## 高级参数
- 最低值率: 80%
- 免打扰时段: 23:00-07:30
"""
        cfg = parse_issue_config(md)
        self.assertTrue(cfg.promo_strict_mode)
        self.assertEqual(cfg.effective_min_worthy_rate, 88.0)
        self.assertEqual(cfg.effective_min_worthy_count, 30)
        self.assertEqual(cfg.platforms, ["京东", "天猫"])
        self.assertEqual(len(cfg.keyword_rules), 1)
        self.assertEqual(cfg.keyword_rules[0].max_price, 300.0)
        self.assertEqual(cfg.quiet_start, (23, 0))
        self.assertEqual(cfg.quiet_end, (7, 30))
        self.assertEqual(len(cfg.parse_warnings), 2)

    def test_evening_recap_config_parsing(self) -> None:
        md_custom = """
## 高级参数
- 晚报复盘时间: 21:30
- 晚报复盘上限: 8
"""
        cfg_custom = parse_issue_config(md_custom)
        self.assertEqual(cfg_custom.evening_recap_time, (21, 30))
        self.assertEqual(cfg_custom.evening_recap_limit, 8)
        self.assertEqual(cfg_custom.parse_warnings, [])

        md_off = """
## 高级参数
- 晚报复盘时间: 关闭
"""
        cfg_off = parse_issue_config(md_off)
        self.assertIsNone(cfg_off.evening_recap_time)
        self.assertEqual(cfg_off.parse_warnings, [])

    def test_keyword_rule_shared_excludes_with_or_branches(self) -> None:
        rule, err = parse_keyword_rule("- MacBook M3 / MacBook M4 -二手 -官翻 | 5000-7000")
        self.assertIsNone(err)
        assert rule is not None
        self.assertEqual(rule.exclude_terms, ["二手", "官翻"])
        self.assertEqual(rule.min_price, 5000.0)
        self.assertEqual(rule.max_price, 7000.0)

    def test_render_updated_issue_body(self) -> None:
        original = "Header\n<!-- AUTO-STATUS-START -->\nold\n<!-- AUTO-STATUS-END -->\nFooter"
        updated = render_updated_issue_body(original, "✅ 新状态")
        self.assertIn("✅ 新状态", updated)
        self.assertNotIn("\nold\n", updated)
        self.assertTrue(updated.endswith("\nFooter"))

        no_marker = "Only body"
        appended = render_updated_issue_body(no_marker, "✅ 首次同步")
        self.assertIn("<!-- AUTO-STATUS-START -->", appended)
        self.assertIn("✅ 首次同步", appended)


if __name__ == "__main__":
    unittest.main()
