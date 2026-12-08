from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import Deal

logger = logging.getLogger(__name__)

DEDUP_WINDOW_SECONDS = 72 * 3600  # 72 hours
RETENTION_SECONDS = 7 * 24 * 3600  # 7 days
PRICE_DROP_MIN_ABS = 10.0  # >= 10 RMB drop
PRICE_DROP_MIN_RATIO = 0.05  # >= 5% drop


class StateStore:
    """JSON-backed state store persisted on the dedicated GitHub `state` branch."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.seen_deals: Dict[str, Dict[str, Any]] = {}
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
        return len(stale_ids)

    def check_duplicate(
        self,
        deal: Deal,
        now_ts: Optional[int] = None,
    ) -> Tuple[bool, bool, Optional[float]]:
        """Check whether a deal should be skipped as duplicate.

        Returns:
            (is_duplicate, is_price_drop, previous_price)
        """
        ts = int(now_ts if now_ts is not None else time.time())
        record = self.seen_deals.get(deal.article_id)
        if not record:
            return False, False, None

        last_pushed = int(record.get("last_pushed") or 0)
        if ts - last_pushed >= DEDUP_WINDOW_SECONDS:
            return False, False, None

        old_price = record.get("price")
        new_price = deal.price_value
        if (
            old_price is not None
            and new_price is not None
            and isinstance(old_price, (int, float))
            and new_price < float(old_price)
        ):
            diff = float(old_price) - new_price
            ratio = diff / float(old_price) if float(old_price) > 0 else 0.0
            if diff >= PRICE_DROP_MIN_ABS or ratio >= PRICE_DROP_MIN_RATIO:
                return False, True, float(old_price)

        return True, False, float(old_price) if isinstance(old_price, (int, float)) else None

    def mark_pushed(self, deals: List[Deal], now_ts: Optional[int] = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        for deal in deals:
            existing = self.seen_deals.get(deal.article_id)
            first_seen = int(existing.get("first_seen", ts)) if existing else ts
            self.seen_deals[deal.article_id] = {
                "first_seen": first_seen,
                "last_pushed": ts,
                "price": deal.price_value,
                "title": deal.title[:80],
            }

    def add_to_night_buffer(self, deals: List[Deal], max_items: int = 80) -> int:
        by_id: Dict[str, Deal] = {d.article_id: d for d in self.night_buffer}
        added = 0
        for deal in deals:
            existing = by_id.get(deal.article_id)
            if not existing:
                by_id[deal.article_id] = deal
                added += 1
            else:
                # Keep better stats / lower price and union matched rules
                if deal.score > existing.score:
                    existing.score = deal.score
                if deal.worthy > existing.worthy:
                    existing.worthy = deal.worthy
                    existing.unworthy = deal.unworthy
                if deal.price_value is not None and (
                    existing.price_value is None or deal.price_value < existing.price_value
                ):
                    existing.price_value = deal.price_value
                    existing.price_text = deal.price_text
                existing.is_super_deal = existing.is_super_deal or deal.is_super_deal
                existing.is_price_drop = existing.is_price_drop or deal.is_price_drop
                existing.merged_count = max(existing.merged_count, deal.merged_count)
                for r in deal.matched_rules:
                    if r not in existing.matched_rules:
                        existing.matched_rules.append(r)

        merged = sorted(
            by_id.values(),
            key=lambda d: (bool(d.matched_rules), d.is_super_deal, d.score),
            reverse=True,
        )
        self.night_buffer = merged[:max_items]
        return added

    def clear_night_buffer(self) -> None:
        self.night_buffer = []
