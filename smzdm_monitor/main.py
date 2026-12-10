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
    last_evening_report_date: str = "",
) -> str:
    """Decide whether this execution should run in 'morning', 'evening', 'quiet', or 'normal' mode.

    Cloudflare Worker triggers every 10 minutes during daytime (08:00-23:50 CST) and
    hourly during quiet hours (00:00-07:00 CST):
      - [quiet_end - 5min, quiet_end + 9min]      (07:55-08:09 CST) -> 'morning' (once/day)
      - [quiet_start, quiet_end - 5min)           (00:00-07:54 CST) -> 'quiet'
      - [evening_time - 5min, evening_time + 19m] (20:55-21:19 CST) -> 'evening' (once/day)
      - otherwise                                 (08:10-23:59 CST) -> 'normal' (10-min fast alerts)
    """
    mode = (override_mode or "auto").strip().lower()
    if mode in ("normal", "morning", "evening", "quiet"):
        return mode

    now_min = now_cst.hour * 60 + now_cst.minute
    today_str = now_cst.strftime("%Y-%m-%d")

    start_min = config.quiet_start[0] * 60 + config.quiet_start[1]
    end_min = config.quiet_end[0] * 60 + config.quiet_end[1]

    if start_min != end_min:
        # 1. Morning digest window: [quiet_end - 5min, quiet_end + 9min] (e.g. 07:55 - 08:09 CST)
        morning_start = (end_min - 5) % 1440
        morning_end = (end_min + 9) % 1440
        in_morning_window = (
            morning_start <= now_min <= morning_end
            if morning_start <= morning_end
            else (now_min >= morning_start or now_min <= morning_end)
        )
        if in_morning_window and last_morning_report_date != today_str:
            return "morning"

        # 2. Quiet hours window: [quiet_start, quiet_end - 5min) (e.g. 00:00 - 07:54 CST)
        eff_start = start_min
        eff_end = (end_min - 5) % 1440
        in_quiet = (
            eff_start <= now_min < eff_end
            if eff_start < eff_end
            else (now_min >= eff_start or now_min < eff_end)
        )
        if in_quiet:
            return "quiet"

        # 3. Fallback catch-up: if 08:00 trigger was missed and night_buffer is still waiting
        if has_night_buffer and last_morning_report_date != today_str:
            return "morning"

    # 4. Evening recap window: [evening_min - 5min, evening_min + 19min] (default 20:55 - 21:19 CST, once/day)
    if config.evening_recap_time is not None and last_evening_report_date != today_str:
        ev_min = config.evening_recap_time[0] * 60 + config.evening_recap_time[1]
        ev_start = (ev_min - 5) % 1440
        ev_end = (ev_min + 19) % 1440
        in_evening_window = (
            ev_start <= now_min <= ev_end
            if ev_start <= ev_end
            else (now_min >= ev_start or now_min <= ev_end)
        )
        if in_evening_window:
            return "evening"

    return "normal"


def _build_product_title(deals: List[Deal], prefix: str = "") -> Tuple[str, str]:
    """Build concrete product-name push summary and card title (avoid generic boilerplate)."""
    top = deals[0]
    effective_prefix = prefix
    if not effective_prefix and top.is_price_drop and top.previous_price is not None and top.price_value is not None:
        drop_amt = round(top.previous_price - top.price_value, 1)
        drop_str = str(int(drop_amt)) if drop_amt == int(drop_amt) else f"{drop_amt:.1f}"
        effective_prefix = f"📉 降¥{drop_str}！"
    lead = f"{top.price_text} {top.title}".strip()
    if len(deals) == 1:
        summary = f"{effective_prefix}{lead}".strip()
        title = summary
        return summary, title

    # Show top product clearly + count of remaining items (and 2nd item if short enough)
    short_top = top.title if len(top.title) <= 28 else top.title[:27] + "…"
    second = deals[1]
    short_second = second.title if len(second.title) <= 20 else second.title[:19] + "…"
    if len(deals) == 2:
        summary = f"{effective_prefix}{top.price_text} {short_top} / {second.price_text} {short_second}"
    else:
        summary = f"{effective_prefix}{top.price_text} {short_top} 等{len(deals)}件"
    title = f"{effective_prefix}{top.price_text} {short_top} 等{len(deals)}件"
    return summary, title


def _enrich_custom_market_refs(
    deals: List[Deal],
    config: MonitorConfig,
    scraper: SmzdmScraper,
    now_ts: int,
) -> None:
    """Attach 30-day SMZDM market price benchmarks to matched custom-keyword deals (max 3 lookups)."""
    if not config.keyword_rules:
        return
    rule_by_label = {r.display_label: r for r in config.keyword_rules}
    lookups = 0
    for deal in deals:
        if not deal.matched_rules or deal.market_ref_text or lookups >= 3:
            continue
        rule = rule_by_label.get(deal.matched_rules[0])
        if not rule:
            continue
        if hasattr(scraper, "fetch_keyword_market_ref"):
            ref = scraper.fetch_keyword_market_ref(deal, rule, now_ts=now_ts)
            if isinstance(ref, str) and ref:
                deal.market_ref_text = ref
            lookups += 1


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
        last_evening_report_date=state.last_evening_report_date,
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
            max_age_hours=config.max_age_hours,
        )
        state.record_price_history(raw_deals, now_ts=now_ts)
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
        morning_max_age = max(config.max_age_hours, 10)
        fresh_result = process_deals(
            raw_deals,
            config,
            state,
            digest_limit=config.morning_digest_limit,
            max_high_priority=5,
            now_ts=now_ts,
            max_age_hours=morning_max_age,
        )
        buffered = list(state.night_buffer)
        # Re-apply block words, strict URL/ID dedup, and freshness in case Issue #1 changed overnight
        if buffered:
            filtered_buf: List[Deal] = []
            for d in buffered:
                full_text = f"{d.title} {d.mall} {d.snippet}".lower()
                if any(bw in full_text for bw in config.block_words):
                    continue
                if d.pub_timestamp > 0 and (now_ts - d.pub_timestamp) > morning_max_age * 3600:
                    continue
                is_dup, _, _ = state.check_duplicate(d, now_ts=now_ts)
                if is_dup:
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
        state.record_price_history(raw_deals, now_ts=now_ts)

        pushed_count = 0
        if morning_deals:
            _enrich_custom_market_refs(morning_deals, config, scraper, now_ts)
            morning_summary, morning_title = _build_product_title(morning_deals, prefix="🌅 早报：")
            html_body = format_digest_html(
                deals=morning_deals,
                title=morning_title,
                subtitle=f"{now.strftime('%m月%d日')} 08:00 夜间精华 + 早间最新好价（共 {len(morning_deals)} 件，已校验有效）",
                is_morning=True,
                config=config,
                expired_filtered=expired_count,
            )
            pusher.send_html(
                summary=morning_summary,
                html_content=html_body,
            )
            state.mark_pushed(morning_deals, now_ts=now_ts)
            state.add_to_daily_recap_pool(morning_deals, today_str=today_str)
            pushed_count = len(morning_deals)
        else:
            logger.info("早报时段无达标好价，静默跳过。")

        state.clear_night_buffer()
        state.last_morning_report_date = today_str
        receipt = _build_status_receipt(
            now, config, "08:00早报", pushed_count=pushed_count
        )
        return receipt, pushed_count

    # 5. Mode C: 21:00 Evening Recap -> today's Top N still-available best deals
    if run_mode == "evening":
        today_start_ts = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        evening_max_age = max(config.max_age_hours, 22)
        fresh_evening = process_deals(
            raw_deals,
            config,
            state,
            digest_limit=max(config.evening_recap_limit * 3, 30),
            max_high_priority=5,
            now_ts=now_ts,
            skip_dedup=True,
            max_age_hours=evening_max_age,
        )
        # Keep strictly today's deals (>= 00:00 CST today)
        live_candidates = [
            d for d in fresh_evening.digest_deals
            if not (d.pub_timestamp > 0 and d.pub_timestamp < today_start_ts)
        ]

        live_ids = {d.article_id for d in raw_deals}
        expired_ids = getattr(scraper, "last_expired_ids", set()) or set()
        allowed_categories = set(config.categories)
        allowed_platforms = set(config.platforms)

        pooled_raw = state.get_daily_recap_pool(today_str)
        pool_live_overlap: List[Deal] = []
        pool_to_verify: List[Deal] = []
        expired_count = 0

        for d in pooled_raw:
            full_text = f"{d.title} {d.mall} {d.snippet}".lower()
            if any(bw in full_text for bw in config.block_words):
                continue
            if allowed_platforms and d.normalized_mall not in allowed_platforms:
                continue
            if not d.matched_rules and d.category not in allowed_categories:
                continue
            if (
                not d.matched_rules
                and config.min_price_hard_floor > 0
                and d.price_value is not None
                and d.price_value < config.min_price_hard_floor
            ):
                continue
            if d.pub_timestamp > 0 and d.pub_timestamp < today_start_ts:
                continue
            if d.article_id in expired_ids:
                expired_count += 1
                continue
            if d.article_id in live_ids:
                pool_live_overlap.append(d)
            else:
                pool_to_verify.append(d)

        verified_pool: List[Deal] = list(pool_live_overlap)
        if pool_to_verify:
            checked_pool, checked_expired = scraper.filter_available_deals(pool_to_verify, max_checks=20)
            verified_pool.extend(checked_pool)
            expired_count += checked_expired

        # Merge live deals (freshest heat/price) + verified daytime pool deals (preserving custom/price badges)
        merged_by_id: Dict[str, Deal] = {}
        for d in live_candidates:
            merged_by_id[d.article_id] = d
        for d in verified_pool:
            if d.article_id not in merged_by_id:
                merged_by_id[d.article_id] = d
            else:
                target = merged_by_id[d.article_id]
                scraper._merge_raw_deal(merged_by_id, d)
                if not target.price_history_badge and d.price_history_badge:
                    target.price_history_badge = d.price_history_badge
                if not target.market_ref_text and d.market_ref_text:
                    target.market_ref_text = d.market_ref_text
                if not target.unit_price_text and d.unit_price_text:
                    target.unit_price_text = d.unit_price_text
                target.is_fast_lane = target.is_fast_lane or d.is_fast_lane
                target.merged_count = max(target.merged_count, d.merged_count)

        evening_candidates, _ = merge_similar_deals(list(merged_by_id.values()))
        evening_candidates.sort(
            key=lambda d: (bool(d.matched_rules), d.is_super_deal, d.score, d.worthy, d.comments),
            reverse=True,
        )
        evening_deals = evening_candidates[: config.evening_recap_limit]
        state.record_price_history(raw_deals, now_ts=now_ts)

        recap_time_label = (
            f"{config.evening_recap_time[0]:02d}:{config.evening_recap_time[1]:02d}"
            if config.evening_recap_time is not None
            else time_str
        )
        pushed_count = 0
        if evening_deals:
            _enrich_custom_market_refs(evening_deals, config, scraper, now_ts)
            evening_summary, evening_title = _build_product_title(evening_deals, prefix="🌙 今晚复盘：")
            html_body = format_digest_html(
                deals=evening_deals,
                title=evening_title,
                subtitle=f"{now.strftime('%m月%d日')} {recap_time_label} 今日精选 Top {len(evening_deals)}（仍有效好价，错过可补单）",
                is_evening=True,
                config=config,
                expired_filtered=expired_count,
            )
            pusher.send_html(
                summary=evening_summary,
                html_content=html_body,
            )
            # Mark any newly surfaced deals as pushed so the next 10-min run won't duplicate them
            newly_pushed = [
                d for d in evening_deals
                if not state.check_duplicate(d, now_ts=now_ts)[0]
            ]
            if newly_pushed:
                state.mark_pushed(newly_pushed, now_ts=now_ts)
            pushed_count = len(evening_deals)
        else:
            logger.info("晚间复盘时段今日无达标有效好价，静默跳过。")

        state.clear_daily_recap_pool()
        state.last_evening_report_date = today_str
        receipt = _build_status_receipt(
            now, config, f"{recap_time_label}复盘", pushed_count=pushed_count
        )
        return receipt, pushed_count

    # 6. Mode D: Normal Active 10-Min Real-Time Mode (NO hourly digest)
    # Push immediately whenever new custom keyword hits OR hot-comment deals (>=15 comments & >=75% worthy) appear
    result = process_deals(
        raw_deals,
        config,
        state,
        digest_limit=config.digest_limit,
        max_high_priority=3,
        now_ts=now_ts,
        max_age_hours=config.max_age_hours,
    )

    deals_to_push = result.digest_deals
    state.record_price_history(raw_deals, now_ts=now_ts)
    if deals_to_push:
        _enrich_custom_market_refs(deals_to_push, config, scraper, now_ts)
        kw_hits = [d for d in deals_to_push if d.matched_rules]
        prefix = "🎯 " if kw_hits else ""
        summary, title = _build_product_title(deals_to_push, prefix=prefix)

        subtitle = (
            f"{now.strftime('%m月%d日 %H:%M')} · 共 {len(deals_to_push)} 件"
            + (f"（含 {len(kw_hits)} 件自定义命中）" if kw_hits else "")
        )
        card_html = format_digest_html(
            deals=deals_to_push,
            title=title,
            subtitle=subtitle,
            is_morning=False,
            config=config,
        )
        single_url = deals_to_push[0].url if len(deals_to_push) == 1 else None
        pusher.send_html(summary=summary, html_content=card_html, url=single_url)
        state.mark_pushed(deals_to_push, now_ts=now_ts)
        if state.last_evening_report_date != today_str:
            state.add_to_daily_recap_pool(deals_to_push, today_str=today_str)
    else:
        logger.info("本次 10 分钟巡检无新命中好价，静默跳过推送。")

    receipt = _build_status_receipt(
        now, config, "10分钟实时", pushed_count=len(deals_to_push)
    )
    return receipt, len(deals_to_push)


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

    now_cst = datetime.now(CST)
    receipt, pushed_count = run_monitor(
        config=config,
        scraper=scraper,
        state=state,
        pusher=pusher,
        now_cst=now_cst,
        override_mode=effective_override,
    )
    state.save()
    logger.info("运行完成：%s", receipt)

    # Throttle pinned Issue status edits on 10-min schedule: update on pushes, hourly :00, morning, failures, or manual runs
    should_update_issue = (
        pushed_count > 0
        or now_cst.minute < 10
        or state.consecutive_failures > 0
        or effective_override != "auto"
        or bool(config.parse_warnings)
    )
    if issue_client and issue_number is not None and not dry_run and should_update_issue:
        try:
            issue_client.update_issue_status(issue_number, original_issue_body, receipt)
        except Exception as exc:
            logger.warning("更新置顶 Issue 状态栏失败（不影响推送）: %s", exc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
