from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config_parser import GitHubIssueClient, parse_issue_config
from .models import Deal, MonitorConfig
from .processor import merge_similar_deals, process_deals
from .scraper import SmzdmScraper
from .state import StateStore
from .wxpusher import (
    WxPusherClient,
    format_digest_html,
    format_error_alert_html,
    format_high_priority_html,
)

logger = logging.getLogger("smzdm_monitor")

CST = timezone(timedelta(hours=8))

# Alert when consecutive failures hit 3, 9, 15, ...
FAILURE_ALERT_THRESHOLD = 3
FAILURE_ALERT_REPEAT_EVERY = 6


def determine_run_mode(
    now_cst: datetime,
    config: MonitorConfig,
    last_morning_report_date: str,
    override_mode: str = "auto",
    has_night_buffer: bool = False,
) -> str:
    """Decide whether this execution should run in 'morning', 'quiet', or 'normal' mode.

    Cron runs at minute :55 every hour (e.g. 07:55 CST -> ~08:00 morning digest).
    We apply a 10-minute lead window before quiet_start and quiet_end so that:
      - 23:55 enters quiet mode for quiet_hours 00:00-08:00
      - 07:55 triggers the 08:00 morning digest (once per day)
    """
    mode = (override_mode or "auto").strip().lower()
    if mode in ("normal", "morning", "quiet"):
        return mode

    start_min = config.quiet_start[0] * 60 + config.quiet_start[1]
    end_min = config.quiet_end[0] * 60 + config.quiet_end[1]
    if start_min == end_min:
        return "normal"

    now_min = now_cst.hour * 60 + now_cst.minute
    today_str = now_cst.strftime("%Y-%m-%d")

    # 1. Morning digest window: [quiet_end - 10min, quiet_end + 55min]
    morning_start = (end_min - 10) % 1440
    morning_end = (end_min + 55) % 1440
    in_morning_window = (
        morning_start <= now_min <= morning_end
        if morning_start <= morning_end
        else (now_min >= morning_start or now_min <= morning_end)
    )
    if in_morning_window and last_morning_report_date != today_str:
        return "morning"

    # 2. Quiet hours window: [quiet_start - 10min, quiet_end - 10min)
    eff_start = (start_min - 10) % 1440
    eff_end = (end_min - 10) % 1440
    in_quiet = (
        eff_start <= now_min < eff_end
        if eff_start < eff_end
        else (now_min >= eff_start or now_min < eff_end)
    )
    if in_quiet:
        return "quiet"

    # 3. Fallback catch-up: if 08:00 cron was severely delayed and night_buffer is still waiting
    if has_night_buffer and last_morning_report_date != today_str:
        return "morning"

    return "normal"


def _build_status_receipt(
    now_cst: datetime,
    config: MonitorConfig,
    mode_label: str,
    pushed_count: int,
    buffered_count: int = 0,
    fetch_failed: bool = False,
) -> str:
    ts = now_cst.strftime("%Y-%m-%d %H:%M")
    parts = [
        f"✅ 上次同步：{ts}" if not fetch_failed else f"⚠️ 上次同步：{ts}（抓取失败）",
        f"模式：{mode_label}",
        f"品类 {len(config.categories)} 个 / 自定义商品 {len(config.keyword_rules)} 条",
    ]
    if config.platforms:
        parts.append(f"限定平台：{','.join(config.platforms)}")
    if config.promo_strict_mode:
        parts.append("🔥 大促严选")
    if mode_label == "夜间静默":
        parts.append(f"夜间缓存 {buffered_count} 条")
    else:
        parts.append(f"本次推送 {pushed_count} 条")

    line = "｜".join(parts)
    if config.parse_warnings:
        line += "\n⚠️ 配置提醒：" + "；".join(config.parse_warnings[:3])
    return line


def run_monitor(
    config: MonitorConfig,
    scraper: SmzdmScraper,
    state: StateStore,
    pusher: WxPusherClient,
    now_cst: Optional[datetime] = None,
    override_mode: str = "auto",
) -> Tuple[str, int]:
    """Execute one full monitoring cycle. Returns (status_receipt, pushed_deals_count)."""
    now = now_cst.astimezone(CST) if now_cst else datetime.now(CST)
    now_ts = int(now.timestamp())
    time_str = now.strftime("%H:%M")
    full_time_str = now.strftime("%Y-%m-%d %H:%M")
    today_str = now.strftime("%Y-%m-%d")

    run_mode = determine_run_mode(
        now,
        config,
        state.last_morning_report_date,
        override_mode,
        has_night_buffer=bool(state.night_buffer),
    )
    logger.info("当前北京时间 %s | 执行模式: %s", full_time_str, run_mode)

    # 1. Fetch site-wide hot rankings + per-category hot feeds + custom keyword searches
    site_deals, site_errors = scraper.fetch_site_deals(categories=config.categories)
    kw_deals: List[Deal] = []
    kw_errors: List[str] = []
    if config.keyword_rules:
        kw_deals, kw_errors = scraper.fetch_keyword_deals(config.keyword_rules)

    # Combine raw deals by article_id
    combined_map: Dict[str, Deal] = {}
    for d in site_deals + kw_deals:
        if d.article_id not in combined_map:
            combined_map[d.article_id] = d
        else:
            scraper._merge_raw_deal(combined_map, d)
    raw_deals = list(combined_map.values())

    # 2. Failure handling (alert only after 3 consecutive total failures)
    if not raw_deals and (site_errors or kw_errors):
        state.consecutive_failures += 1
        state.last_run_at = now.isoformat(timespec="seconds")
        all_errors = site_errors + kw_errors
        logger.error("本次抓取 0 条数据，连续失败次数: %d", state.consecutive_failures)
        should_alert = (
            state.consecutive_failures == FAILURE_ALERT_THRESHOLD
            or (
                state.consecutive_failures > FAILURE_ALERT_THRESHOLD
                and (state.consecutive_failures - FAILURE_ALERT_THRESHOLD) % FAILURE_ALERT_REPEAT_EVERY == 0
            )
        )
        if should_alert and run_mode != "quiet":
            html_body = format_error_alert_html(state.consecutive_failures, all_errors, full_time_str)
            pusher.send_html(
                summary=f"⚠️ 什么值得买监控连续 {state.consecutive_failures} 次抓取失败",
                html_content=html_body,
            )
        receipt = _build_status_receipt(
            now, config, "抓取异常", pushed_count=0, fetch_failed=True
        )
        return receipt, 0

    # Reset consecutive failure counter on any successful scrape
    state.consecutive_failures = 0
    state.last_run_at = now.isoformat(timespec="seconds")

    # 3. Mode A: Night Quiet Mode -> filter & buffer without pushing
    if run_mode == "quiet":
        result = process_deals(
            raw_deals,
            config,
            state,
            digest_limit=config.morning_digest_limit,
            max_high_priority=5,
            now_ts=now_ts,
        )
        added = state.add_to_night_buffer(result.digest_deals)
        logger.info(
            "夜间免打扰静默运行：抓取 %d 条，新增缓存 %d 条，当前夜报池共 %d 条",
            len(raw_deals),
            added,
            len(state.night_buffer),
        )
        receipt = _build_status_receipt(
            now, config, "夜间静默", pushed_count=0, buffered_count=len(state.night_buffer)
        )
        return receipt, 0

    # 4. Mode B: 08:00 Morning Digest -> verify night buffer availability + merge with fresh deals
    if run_mode == "morning":
        fresh_result = process_deals(
            raw_deals,
            config,
            state,
            digest_limit=config.morning_digest_limit,
            max_high_priority=5,
            now_ts=now_ts,
        )
        buffered = list(state.night_buffer)
        # Re-apply block words and 24h freshness in case user updated Issue #1 overnight
        if buffered:
            filtered_buf: List[Deal] = []
            for d in buffered:
                full_text = f"{d.title} {d.mall} {d.snippet}".lower()
                if any(bw in full_text for bw in config.block_words):
                    continue
                if d.pub_timestamp > 0 and (now_ts - d.pub_timestamp) > 30 * 3600:
                    continue
                filtered_buf.append(d)
            buffered = filtered_buf

        expired_count = 0
        if buffered:
            buffered, expired_count = scraper.filter_available_deals(buffered, max_checks=25)

        # Merge verified night buffer + fresh deals by article_id then similar-title merge
        merged_by_id: Dict[str, Deal] = {}
        for d in buffered + fresh_result.digest_deals:
            if d.article_id not in merged_by_id:
                merged_by_id[d.article_id] = d
            else:
                scraper._merge_raw_deal(merged_by_id, d)

        morning_candidates, _ = merge_similar_deals(list(merged_by_id.values()))
        morning_candidates.sort(
            key=lambda d: (bool(d.matched_rules), d.is_super_deal, d.score, d.worthy),
            reverse=True,
        )
        morning_deals = morning_candidates[: config.morning_digest_limit]

        pushed_count = 0
        if morning_deals:
            html_body = format_digest_html(
                deals=morning_deals,
                title=f"🌅 什么值得买 08:00 好价早报（共 {len(morning_deals)} 条）",
                subtitle=f"{now.strftime('%m月%d日')} 夜间精华 + 早间最新好价（已校验有效）",
                is_morning=True,
                config=config,
                expired_filtered=expired_count,
            )
            pusher.send_html(
                summary=f"🌅 08:00 什么值得买好价早报（共 {len(morning_deals)} 条精选）",
                html_content=html_body,
            )
            state.mark_pushed(morning_deals, now_ts=now_ts)
            pushed_count = len(morning_deals)
        else:
            logger.info("早报时段无达标好价，静默跳过。")

        state.clear_night_buffer()
        state.last_morning_report_date = today_str
        receipt = _build_status_receipt(
            now, config, "08:00早报", pushed_count=pushed_count
        )
        return receipt, pushed_count

    # 5. Mode C: Normal Active Hourly Mode -> high-priority single alerts + 1 hourly digest
    result = process_deals(
        raw_deals,
        config,
        state,
        digest_limit=config.digest_limit,
        max_high_priority=3,
        now_ts=now_ts,
    )

    pushed_ids: Dict[str, Deal] = {}

    # Track A: Standalone high-priority alerts (custom keyword hits / super deals)
    for deal in result.high_priority_deals:
        tag_prefix = "🎯 关键词命中" if deal.matched_rules else "🔥 全站神价"
        alert_summary = f"{tag_prefix} | {deal.price_text} {deal.title}"
        alert_html = format_high_priority_html(deal, full_time_str)
        pusher.send_html(summary=alert_summary, html_content=alert_html, url=deal.url)
        pushed_ids[deal.article_id] = deal

    # Track B: Hourly digest (1 combined HTML message)
    if result.digest_deals:
        digest_html = format_digest_html(
            deals=result.digest_deals,
            title=f"🛒 什么值得买好价汇总（{time_str} | 共 {len(result.digest_deals)} 条）",
            subtitle=f"{now.strftime('%m月%d日 %H:%M')} 全站精选",
            is_morning=False,
            config=config,
        )
        pusher.send_html(
            summary=f"🛒 什么值得买好价汇总（{time_str}｜共 {len(result.digest_deals)} 条）",
            html_content=digest_html,
        )
        for deal in result.digest_deals:
            pushed_ids[deal.article_id] = deal
    else:
        logger.info("本小时无达标好价，静默跳过推送。")

    if pushed_ids:
        state.mark_pushed(list(pushed_ids.values()), now_ts=now_ts)

    receipt = _build_status_receipt(
        now, config, "常规每小时", pushed_count=len(pushed_ids)
    )
    return receipt, len(pushed_ids)


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    run_mode = os.getenv("RUN_MODE", "auto").strip().lower()
    dry_run = run_mode == "dry_run" or os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
    effective_override = "normal" if run_mode == "dry_run" else run_mode

    state_file = os.getenv("STATE_FILE", "state_data/state.json")
    state = StateStore(state_file)
    state.load()

    # Load config from local file (for local testing) OR pinned GitHub Issue
    local_config_file = os.getenv("LOCAL_CONFIG_FILE", "").strip()
    issue_client: Optional[GitHubIssueClient] = None
    issue_number: Optional[int] = None
    original_issue_body: str = ""

    if local_config_file:
        body = Path(local_config_file).read_text(encoding="utf-8")
        config = parse_issue_config(body)
    else:
        repo = os.getenv("GITHUB_REPOSITORY", "").strip()
        gh_token = os.getenv("GITHUB_TOKEN", "").strip()
        if not repo or not gh_token:
            logger.error("缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN（本地运行可设置 LOCAL_CONFIG_FILE）。")
            return 1
        issue_client = GitHubIssueClient(repo=repo, token=gh_token)
        explicit_num_str = os.getenv("CONFIG_ISSUE_NUMBER", "").strip()
        explicit_num = int(explicit_num_str) if explicit_num_str.isdigit() else None
        issue_number = issue_client.find_config_issue_number(explicit_number=explicit_num)
        issue_number, original_issue_body = issue_client.fetch_issue(issue_number)
        config = parse_issue_config(original_issue_body)

    app_token = os.getenv("WXPUSHER_APP_TOKEN", "").strip()
    uids_raw = os.getenv("WXPUSHER_UIDS", "").strip()
    uids = [u.strip() for u in uids_raw.replace("，", ",").split(",") if u.strip()]

    scraper = SmzdmScraper()
    pusher = WxPusherClient(app_token=app_token, uids=uids, dry_run=dry_run)

    receipt, pushed_count = run_monitor(
        config=config,
        scraper=scraper,
        state=state,
        pusher=pusher,
        override_mode=effective_override,
    )
    state.save()
    logger.info("运行完成：%s", receipt)

    # Update pinned GitHub Issue status footer (skip during dry_run)
    if issue_client and issue_number is not None and not dry_run:
        try:
            issue_client.update_issue_status(issue_number, original_issue_body, receipt)
        except Exception as exc:
            logger.warning("更新置顶 Issue 状态栏失败（不影响推送）: %s", exc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
