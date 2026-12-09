from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .models import Deal

logger = logging.getLogger(__name__)

DEDUP_WINDOW_SECONDS = 14 * 24 * 3600  # 14 days strict link & ID dedup
RETENTION_SECONDS = 14 * 24 * 3600  # 14 days retention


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


class StateStore:
    """JSON-backed state store persisted on the dedicated GitHub `state` branch."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.seen_deals: Dict[str, Dict[str, Any]] = {}
        self.seen_urls: Dict[str, int] = {}
        self.night_buffer: List[Deal] = []
        self.consecutive_failures: int = 0
        self.last_morning_report_date: str = ""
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
        self.seen_urls = {
            str(k): int(v)
            for k, v in (raw.get("seen_urls") or {}).items()
            if k and v
        }
        # Backfill seen_urls from legacy seen_deals entries (article_id -> canonical smzdm URL)
        for aid, meta in self.seen_deals.items():
            if not isinstance(meta, dict):
                continue
            ts = int(meta.get("last_pushed") or meta.get("first_seen") or 0)
            url = normalize_dedup_url(str(meta.get("url") or f"https://www.smzdm.com/p/{aid}/"))
            if url and url not in self.seen_urls and ts > 0:
                self.seen_urls[url] = ts

        self.night_buffer = [
            Deal.from_dict(item)
            for item in (raw.get("night_buffer") or [])
            if isinstance(item, dict) and item.get("article_id")
        ]
        self.consecutive_failures = int(raw.get("consecutive_failures") or 0)
        self.last_morning_report_date = str(raw.get("last_morning_report_date") or "")
        self.last_run_at = str(raw.get("last_run_at") or "")

    def save(self, now_ts: Optional[int] = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        self.prune_old_seen(ts)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "seen_deals": self.seen_deals,
            "seen_urls": self.seen_urls,
            "night_buffer": [d.to_dict() for d in self.night_buffer],
            "consecutive_failures": self.consecutive_failures,
            "last_morning_report_date": self.last_morning_report_date,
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

        stale_urls = [u for u, pushed_ts in self.seen_urls.items() if int(pushed_ts or 0) < cutoff]
        for u in stale_urls:
            del self.seen_urls[u]
        return len(stale_ids) + len(stale_urls)

    def check_duplicate(
        self,
        deal: Deal,
        now_ts: Optional[int] = None,
    ) -> Tuple[bool, bool, Optional[float]]:
        """Strictly eliminate any deal whose article_id OR normalized URL was already pushed.

        Returns:
            (is_duplicate, is_price_drop, previous_price)
        """
        ts = int(now_ts if now_ts is not None else time.time())

        # 1. Check article_id
        record = self.seen_deals.get(deal.article_id)
        if record:
            last_pushed = int(record.get("last_pushed") or 0)
            if ts - last_pushed < DEDUP_WINDOW_SECONDS:
                old_price = record.get("price")
                return True, False, float(old_price) if isinstance(old_price, (int, float)) else None

        # 2. Check normalized URL
        norm_url = normalize_dedup_url(deal.url)
        if norm_url:
            url_pushed = self.seen_urls.get(norm_url)
            if url_pushed is not None and ts - int(url_pushed) < DEDUP_WINDOW_SECONDS:
                return True, False, None

        return False, False, None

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
                self.seen_urls[norm_url] = ts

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
                existing.merged_count = max(existing.merged_count, deal.merged_count)
                for r in deal.matched_rules:
                    if r not in existing.matched_rules:
                        existing.matched_rules.append(r)

        merged = sorted(
            by_id.values(),
            key=lambda d: (bool(d.matched_rules), d.comments, d.score),
            reverse=True,
        )
        self.night_buffer = merged[:max_items]
        return added

    def clear_night_buffer(self) -> None:
        self.night_buffer = []
