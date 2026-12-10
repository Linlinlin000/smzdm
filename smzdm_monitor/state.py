from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .models import Deal

logger = logging.getLogger(__name__)

DEDUP_WINDOW_SECONDS = 14 * 24 * 3600  # 14 days link & ID dedup
RETENTION_SECONDS = 14 * 24 * 3600  # 14 days seen-deal retention
PRICE_HISTORY_RETENTION_SECONDS = 90 * 24 * 3600  # 90 days historical price book
MAX_PRICE_HISTORY_KEYS = 5000

# Big price-drop exception for re-pushing the same link: >= 10% OR >= 50 RMB cheaper
BIG_PRICE_DROP_MIN_RATIO = 0.10
BIG_PRICE_DROP_MIN_ABS = 50.0

PRODUCT_KEY_NOISE = [
    r"\[[^\]]*\]",
    r"【[^】]*】",
    r"\([^)]*\)",
    r"（[^）]*）",
    r"(?:¥|￥)\s*\d+(?:\.\d+)?",
    r"\d+(?:\.\d+)?\s*(?:元|块)",
    r"(?:京东|天猫|淘宝|拼多多|苏宁|唯品会|亚马逊|抖音|自营|旗舰店|官方|百亿补贴|包邮|凑单|拍\d+件|折合|历史低价|绝对值|神价|好价|券后|到手价|领券|立减|满减|plus会员|plus|88vip|国家补贴|国补|今日必买|值友专享|再降价|限今天|新品|热销爆款)",
]


def normalize_dedup_url(url: str) -> str:
    """Normalize a deal URL for strict duplicate-link elimination (strip query/fragment/slash)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        parts = urlsplit(raw)
        scheme = (parts.scheme or "https").lower()
        netloc = parts.netloc.lower()
        path = parts.path.rstrip("/")
        if not netloc:
            return raw.rstrip("/").lower()
        return urlunsplit((scheme, netloc, path, "", ""))
    except Exception:
        return raw.rstrip("/").lower()


def make_product_key(title: str) -> str:
    """Create a stable compact product signature for the 90-day historical price book."""
    text = (title or "").lower()
    for pat in PRODUCT_KEY_NOISE:
        text = re.sub(pat, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[^\w\u4e00-\u9fff]+", "", text).strip()
    if len(text) < 6:
        return ""
    return text[:28]


def _is_big_price_drop(old_price: Optional[float], new_price: Optional[float]) -> bool:
    if old_price is None or new_price is None:
        return False
    if old_price <= 0 or new_price <= 0 or new_price >= old_price:
        return False
    diff = old_price - new_price
    ratio = diff / old_price
    return diff >= BIG_PRICE_DROP_MIN_ABS or ratio >= BIG_PRICE_DROP_MIN_RATIO


class StateStore:
    """JSON-backed state store persisted on the dedicated GitHub `state` branch."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.seen_deals: Dict[str, Dict[str, Any]] = {}
        self.seen_urls: Dict[str, Dict[str, Any]] = {}
        self.price_history: Dict[str, Dict[str, Any]] = {}
        self.night_buffer: List[Deal] = []
        self.daily_recap_date: str = ""
        self.daily_recap_pool: List[Deal] = []
        self.consecutive_failures: int = 0
        self.last_morning_report_date: str = ""
        self.last_evening_report_date: str = ""
        self.last_run_at: str = ""

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("状态文件读取失败，将使用空状态: %s", exc)
            return

        self.seen_deals = dict(raw.get("seen_deals") or {})

        # Backward compatible: seen_urls values may be legacy int timestamp OR {"ts": int, "price": float|None}
        loaded_urls: Dict[str, Dict[str, Any]] = {}
        for k, v in (raw.get("seen_urls") or {}).items():
            if not k:
                continue
            if isinstance(v, dict):
                ts = int(v.get("ts") or 0)
                if ts > 0:
                    loaded_urls[str(k)] = {"ts": ts, "price": v.get("price")}
            elif isinstance(v, (int, float)) and v > 0:
                loaded_urls[str(k)] = {"ts": int(v), "price": None}
        self.seen_urls = loaded_urls

        # Backfill seen_urls from seen_deals entries
        for aid, meta in self.seen_deals.items():
            if not isinstance(meta, dict):
                continue
            ts = int(meta.get("last_pushed") or meta.get("first_seen") or 0)
            url = normalize_dedup_url(str(meta.get("url") or f"https://www.smzdm.com/p/{aid}/"))
            if url and ts > 0 and url not in self.seen_urls:
                self.seen_urls[url] = {"ts": ts, "price": meta.get("price")}

        self.price_history = {
            str(k): dict(v)
            for k, v in (raw.get("price_history") or {}).items()
            if k and isinstance(v, dict)
        }

        self.night_buffer = [
            Deal.from_dict(item)
            for item in (raw.get("night_buffer") or [])
            if isinstance(item, dict) and item.get("article_id")
        ]
        self.daily_recap_date = str(raw.get("daily_recap_date") or "")
        self.daily_recap_pool = [
            Deal.from_dict(item)
            for item in (raw.get("daily_recap_pool") or [])
            if isinstance(item, dict) and item.get("article_id")
        ]
        self.consecutive_failures = int(raw.get("consecutive_failures") or 0)
        self.last_morning_report_date = str(raw.get("last_morning_report_date") or "")
        self.last_evening_report_date = str(raw.get("last_evening_report_date") or "")
        self.last_run_at = str(raw.get("last_run_at") or "")

    def save(self, now_ts: Optional[int] = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        self.prune_old_seen(ts)
        self.prune_price_history(ts)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "seen_deals": self.seen_deals,
            "seen_urls": self.seen_urls,
            "price_history": self.price_history,
            "night_buffer": [d.to_dict() for d in self.night_buffer],
            "daily_recap_date": self.daily_recap_date,
            "daily_recap_pool": [d.to_dict() for d in self.daily_recap_pool],
            "consecutive_failures": self.consecutive_failures,
            "last_morning_report_date": self.last_morning_report_date,
            "last_evening_report_date": self.last_evening_report_date,
            "last_run_at": self.last_run_at,
        }
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def prune_old_seen(self, now_ts: Optional[int] = None) -> int:
        ts = int(now_ts if now_ts is not None else time.time())
        cutoff = ts - RETENTION_SECONDS
        stale_ids = [
            aid
            for aid, meta in self.seen_deals.items()
            if int(meta.get("last_pushed") or meta.get("first_seen") or 0) < cutoff
        ]
        for aid in stale_ids:
            del self.seen_deals[aid]

        stale_urls = [
            u
            for u, info in self.seen_urls.items()
            if int((info.get("ts") if isinstance(info, dict) else info) or 0) < cutoff
        ]
        for u in stale_urls:
            del self.seen_urls[u]
        return len(stale_ids) + len(stale_urls)

    def prune_price_history(self, now_ts: Optional[int] = None) -> int:
        ts = int(now_ts if now_ts is not None else time.time())
        cutoff = ts - PRICE_HISTORY_RETENTION_SECONDS
        removed = 0
        stale_keys = [
            k for k, meta in self.price_history.items() if int(meta.get("last_seen") or 0) < cutoff
        ]
        for k in stale_keys:
            del self.price_history[k]
            removed += 1

        if len(self.price_history) > MAX_PRICE_HISTORY_KEYS:
            ranked = sorted(
                self.price_history.items(),
                key=lambda kv: int(kv[1].get("last_seen") or 0),
                reverse=True,
            )
            self.price_history = dict(ranked[:MAX_PRICE_HISTORY_KEYS])
            removed += len(ranked) - MAX_PRICE_HISTORY_KEYS
        return removed

    def check_duplicate(
        self,
        deal: Deal,
        now_ts: Optional[int] = None,
    ) -> Tuple[bool, bool, Optional[float]]:
        """Check article_id and normalized URL within 14 days, allowing big price-drop re-pushes.

        Big price-drop exception: >= 10% OR >= 50 RMB lower than last pushed price.

        Returns:
            (is_duplicate, is_price_drop, previous_price)
        """
        ts = int(now_ts if now_ts is not None else time.time())

        matched_old_price: Optional[float] = None
        seen_within_window = False

        # 1. Check article_id
        record = self.seen_deals.get(deal.article_id)
        if record:
            last_pushed = int(record.get("last_pushed") or 0)
            if ts - last_pushed < DEDUP_WINDOW_SECONDS:
                seen_within_window = True
                old_p = record.get("price")
                if isinstance(old_p, (int, float)):
                    matched_old_price = float(old_p)

        # 2. Check normalized URL
        norm_url = normalize_dedup_url(deal.url)
        if norm_url and norm_url in self.seen_urls:
            info = self.seen_urls[norm_url]
            url_ts = int((info.get("ts") if isinstance(info, dict) else info) or 0)
            if ts - url_ts < DEDUP_WINDOW_SECONDS:
                seen_within_window = True
                url_p = info.get("price") if isinstance(info, dict) else None
                if matched_old_price is None and isinstance(url_p, (int, float)):
                    matched_old_price = float(url_p)

        if not seen_within_window:
            return False, False, None

        if _is_big_price_drop(matched_old_price, deal.price_value):
            return False, True, matched_old_price

        return True, False, matched_old_price

    def evaluate_price_history(self, deal: Deal) -> str:
        """Compare a deal's price against the 90-day self-built historical price book."""
        if deal.price_value is None or deal.price_value <= 0:
            return ""
        key = make_product_key(deal.title)
        if not key:
            return ""
        hist = self.price_history.get(key)
        if not hist:
            return ""

        min_p = hist.get("min_price")
        avg_p = hist.get("avg_price")
        count = int(hist.get("count") or 0)
        if not isinstance(min_p, (int, float)) or min_p <= 0 or count < 1:
            return ""

        cur = deal.price_value
        min_f = float(min_p)
        avg_f = float(avg_p) if isinstance(avg_p, (int, float)) and avg_p > 0 else min_f

        # 1. New 90-day low (at least 3% or 5 RMB lower than previous minimum)
        if cur < min_f and ((min_f - cur) >= 5.0 or (min_f - cur) / min_f >= 0.03):
            diff = round(min_f - cur, 1)
            diff_str = str(int(diff)) if diff == int(diff) else f"{diff:.1f}"
            return f"🏆 90天新低(前低¥{min_f:g}，省¥{diff_str})"

        # 2. Noticeably below 90-day average (requires >= 2 prior samples)
        if count >= 2 and cur <= avg_f * 0.90 and (avg_f - cur) >= 5.0:
            pct = round((1.0 - cur / avg_f) * 100)
            return f"📉 低于90天均价{pct}%(均¥{avg_f:g})"

        # 3. Warning if significantly more expensive than recent 90-day low
        if cur >= min_f * 1.12 and (cur - min_f) >= 10.0:
            return f"⚠️ 近90天曾低至¥{min_f:g}"

        return ""

    def record_price_history(self, deals: List[Deal], now_ts: Optional[int] = None) -> int:
        """Silently record all fetched deals' prices into the 90-day historical price book."""
        ts = int(now_ts if now_ts is not None else time.time())
        updated = 0
        for deal in deals:
            if deal.price_value is None or deal.price_value <= 0:
                continue
            key = make_product_key(deal.title)
            if not key:
                continue
            price = round(float(deal.price_value), 2)
            existing = self.price_history.get(key)
            if not existing:
                self.price_history[key] = {
                    "min_price": price,
                    "max_price": price,
                    "avg_price": price,
                    "last_price": price,
                    "count": 1,
                    "last_seen": ts,
                    "last_article_id": deal.article_id,
                    "sample_title": deal.title[:60],
                }
                updated += 1
            else:
                # Avoid double-counting the exact same article_id at the exact same price every 10 mins
                if (
                    existing.get("last_article_id") == deal.article_id
                    and existing.get("last_price") == price
                ):
                    existing["last_seen"] = ts
                    continue
                old_count = int(existing.get("count") or 1)
                old_avg = float(existing.get("avg_price") or price)
                new_count = old_count + 1
                new_avg = round(((old_avg * old_count) + price) / new_count, 2)
                existing["min_price"] = min(float(existing.get("min_price") or price), price)
                existing["max_price"] = max(float(existing.get("max_price") or price), price)
                existing["avg_price"] = new_avg
                existing["last_price"] = price
                existing["count"] = new_count
                existing["last_seen"] = ts
                existing["last_article_id"] = deal.article_id
                updated += 1
        return updated

    def mark_pushed(self, deals: List[Deal], now_ts: Optional[int] = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        for deal in deals:
            existing = self.seen_deals.get(deal.article_id)
            first_seen = int(existing.get("first_seen", ts)) if existing else ts
            norm_url = normalize_dedup_url(deal.url)
            self.seen_deals[deal.article_id] = {
                "first_seen": first_seen,
                "last_pushed": ts,
                "price": deal.price_value,
                "url": norm_url,
                "title": deal.title[:80],
            }
            if norm_url:
                self.seen_urls[norm_url] = {"ts": ts, "price": deal.price_value}

    def add_to_night_buffer(self, deals: List[Deal], max_items: int = 80) -> int:
        by_id: Dict[str, Deal] = {d.article_id: d for d in self.night_buffer}
        added = 0
        for deal in deals:
            existing = by_id.get(deal.article_id)
            if not existing:
                by_id[deal.article_id] = deal
                added += 1
            else:
                if deal.score > existing.score:
                    existing.score = deal.score
                if deal.worthy > existing.worthy:
                    existing.worthy = deal.worthy
                    existing.unworthy = deal.unworthy
                if deal.comments > existing.comments:
                    existing.comments = deal.comments
                if deal.price_value is not None and (
                    existing.price_value is None or deal.price_value < existing.price_value
                ):
                    existing.price_value = deal.price_value
                    existing.price_text = deal.price_text
                existing.is_super_deal = existing.is_super_deal or deal.is_super_deal
                existing.is_fast_lane = existing.is_fast_lane or deal.is_fast_lane
                existing.is_price_drop = existing.is_price_drop or deal.is_price_drop
                if existing.previous_price is None:
                    existing.previous_price = deal.previous_price
                if not existing.price_history_badge and deal.price_history_badge:
                    existing.price_history_badge = deal.price_history_badge
                if not existing.unit_price_text and deal.unit_price_text:
                    existing.unit_price_text = deal.unit_price_text
                existing.merged_count = max(existing.merged_count, deal.merged_count)
                for r in deal.matched_rules:
                    if r not in existing.matched_rules:
                        existing.matched_rules.append(r)

        merged = sorted(
            by_id.values(),
            key=lambda d: (bool(d.matched_rules), d.is_price_drop, d.is_fast_lane, d.comments, d.score),
            reverse=True,
        )
        self.night_buffer = merged[:max_items]
        return added

    def clear_night_buffer(self) -> None:
        self.night_buffer = []

    def add_to_daily_recap_pool(self, deals: List[Deal], today_str: str, max_items: int = 60) -> int:
        """Record today's pushed/qualified deals so the 21:00 evening recap never misses daytime gems."""
        if self.daily_recap_date != today_str:
            self.daily_recap_date = today_str
            self.daily_recap_pool = []

        by_id: Dict[str, Deal] = {d.article_id: d for d in self.daily_recap_pool}
        added = 0
        for deal in deals:
            existing = by_id.get(deal.article_id)
            if not existing:
                by_id[deal.article_id] = Deal.from_dict(deal.to_dict())
                added += 1
            else:
                if deal.score > existing.score:
                    existing.score = deal.score
                if deal.worthy > existing.worthy:
                    existing.worthy = deal.worthy
                    existing.unworthy = deal.unworthy
                if deal.comments > existing.comments:
                    existing.comments = deal.comments
                if deal.collections > existing.collections:
                    existing.collections = deal.collections
                if deal.price_value is not None and (
                    existing.price_value is None or deal.price_value < existing.price_value
                ):
                    existing.price_value = deal.price_value
                    existing.price_text = deal.price_text
                existing.is_super_deal = existing.is_super_deal or deal.is_super_deal
                existing.is_fast_lane = existing.is_fast_lane or deal.is_fast_lane
                existing.is_price_drop = existing.is_price_drop or deal.is_price_drop
                if existing.previous_price is None:
                    existing.previous_price = deal.previous_price
                if not existing.price_history_badge and deal.price_history_badge:
                    existing.price_history_badge = deal.price_history_badge
                if not existing.market_ref_text and deal.market_ref_text:
                    existing.market_ref_text = deal.market_ref_text
                if not existing.unit_price_text and deal.unit_price_text:
                    existing.unit_price_text = deal.unit_price_text
                existing.merged_count = max(existing.merged_count, deal.merged_count)
                for r in deal.matched_rules:
                    if r not in existing.matched_rules:
                        existing.matched_rules.append(r)

        merged = sorted(
            by_id.values(),
            key=lambda d: (bool(d.matched_rules), d.is_super_deal, d.score, d.worthy, d.comments),
            reverse=True,
        )
        self.daily_recap_pool = merged[:max_items]
        return added

    def get_daily_recap_pool(self, today_str: str) -> List[Deal]:
        if self.daily_recap_date != today_str:
            return []
        return [Deal.from_dict(d.to_dict()) for d in self.daily_recap_pool]

    def clear_daily_recap_pool(self) -> None:
        self.daily_recap_pool = []
