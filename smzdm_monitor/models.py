from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class KeywordBranch:
    """One OR-branch of a custom keyword rule (all include_terms must match)."""

    include_terms: List[str]
    exclude_terms: List[str] = field(default_factory=list)


@dataclass
class KeywordRule:
    """Custom multi-product rule parsed from the pinned GitHub Issue."""

    raw: str
    branches: List[KeywordBranch]
    exclude_terms: List[str] = field(default_factory=list)
    min_price: Optional[float] = None
    max_price: Optional[float] = None

    @property
    def search_queries(self) -> List[str]:
        """Return search queries suitable for SMZDM keyword search endpoints."""
        queries: List[str] = []
        for branch in self.branches:
            q = " ".join(branch.include_terms).strip()
            if q and q not in queries:
                queries.append(q)
        return queries

    @property
    def display_label(self) -> str:
        """Compact label shown in alert cards."""
        base = " / ".join(" ".join(b.include_terms) for b in self.branches)
        if self.min_price is not None and self.max_price is not None:
            return f"{base} ({self._fmt_num(self.min_price)}-{self._fmt_num(self.max_price)}元)"
        if self.max_price is not None:
            return f"{base} (≤{self._fmt_num(self.max_price)}元)"
        if self.min_price is not None:
            return f"{base} (≥{self._fmt_num(self.min_price)}元)"
        return base

    @staticmethod
    def _fmt_num(val: float) -> str:
        return str(int(val)) if val == int(val) else f"{val:.2f}".rstrip("0").rstrip(".")


@dataclass
class MonitorConfig:
    """User configuration parsed from the pinned GitHub Issue."""

    promo_strict_mode: bool = False
    categories: List[str] = field(default_factory=list)
    platforms: List[str] = field(default_factory=list)  # empty means all platforms
    keyword_rules: List[KeywordRule] = field(default_factory=list)
    block_words: List[str] = field(default_factory=list)
    min_worthy_rate: float = 82.0
    min_worthy_count: int = 15
    min_comment_count: int = 25
    custom_min_worthy_rate: float = 75.0
    custom_min_worthy_count: int = 5
    custom_min_comment_count: int = 5
    low_price_threshold: float = 10.0
    low_price_min_comments: int = 60
    low_price_min_worthy_rate: float = 90.0
    high_price_threshold: float = 300.0
    high_price_min_comments: int = 12
    high_price_min_worthy: int = 15
    high_price_min_worthy_rate: float = 85.0
    min_price_hard_floor: float = 20.0
    max_age_hours: int = 6
    digest_limit: int = 12
    morning_digest_limit: int = 18
    evening_recap_time: Optional[Tuple[int, int]] = (21, 0)
    evening_recap_limit: int = 10
    quiet_start: Tuple[int, int] = (0, 0)
    quiet_end: Tuple[int, int] = (8, 0)
    parse_warnings: List[str] = field(default_factory=list)

    @property
    def effective_min_worthy_rate(self) -> float:
        return max(self.min_worthy_rate, 88.0) if self.promo_strict_mode else self.min_worthy_rate

    @property
    def effective_min_worthy_count(self) -> int:
        return max(self.min_worthy_count, 30) if self.promo_strict_mode else self.min_worthy_count

    @property
    def effective_min_comment_count(self) -> int:
        return max(self.min_comment_count, 35) if self.promo_strict_mode else self.min_comment_count


@dataclass
class Deal:
    """Normalized SMZDM deal item."""

    article_id: str
    title: str
    price_text: str
    price_value: Optional[float]
    mall: str
    normalized_mall: str
    category: str
    raw_category: str
    url: str
    image_url: str = ""
    worthy: int = 0
    unworthy: int = 0
    comments: int = 0
    collections: int = 0
    pub_timestamp: int = 0
    pub_date_text: str = ""
    snippet: str = ""
    official_tags: List[str] = field(default_factory=list)
    threshold_tags: List[str] = field(default_factory=list)
    matched_rules: List[str] = field(default_factory=list)
    is_super_deal: bool = False
    is_fast_lane: bool = False
    is_price_drop: bool = False
    previous_price: Optional[float] = None
    price_history_badge: str = ""
    market_ref_text: str = ""
    unit_price_text: str = ""
    merged_count: int = 1
    score: float = 0.0
    source: str = "feed"
    captured_at: str = ""

    @property
    def worthy_rate(self) -> float:
        total = self.worthy + self.unworthy
        if total <= 0:
            return 0.0
        return round((self.worthy / total) * 100.0, 1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "article_id": self.article_id,
            "title": self.title,
            "price_text": self.price_text,
            "price_value": self.price_value,
            "mall": self.mall,
            "normalized_mall": self.normalized_mall,
            "category": self.category,
            "raw_category": self.raw_category,
            "url": self.url,
            "image_url": self.image_url,
            "worthy": self.worthy,
            "unworthy": self.unworthy,
            "comments": self.comments,
            "collections": self.collections,
            "pub_timestamp": self.pub_timestamp,
            "pub_date_text": self.pub_date_text,
            "snippet": self.snippet,
            "official_tags": list(self.official_tags),
            "threshold_tags": list(self.threshold_tags),
            "matched_rules": list(self.matched_rules),
            "is_super_deal": self.is_super_deal,
            "is_fast_lane": self.is_fast_lane,
            "is_price_drop": self.is_price_drop,
            "previous_price": self.previous_price,
            "price_history_badge": self.price_history_badge,
            "market_ref_text": self.market_ref_text,
            "unit_price_text": self.unit_price_text,
            "merged_count": self.merged_count,
            "score": self.score,
            "source": self.source,
            "captured_at": self.captured_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Deal":
        return cls(
            article_id=str(data.get("article_id", "")),
            title=str(data.get("title", "")),
            price_text=str(data.get("price_text", "")),
            price_value=data.get("price_value"),
            mall=str(data.get("mall", "")),
            normalized_mall=str(data.get("normalized_mall", "")),
            category=str(data.get("category", "其他")),
            raw_category=str(data.get("raw_category", "")),
            url=str(data.get("url", "")),
            image_url=str(data.get("image_url", "")),
            worthy=int(data.get("worthy", 0) or 0),
            unworthy=int(data.get("unworthy", 0) or 0),
            comments=int(data.get("comments", 0) or 0),
            collections=int(data.get("collections", 0) or 0),
            pub_timestamp=int(data.get("pub_timestamp", 0) or 0),
            pub_date_text=str(data.get("pub_date_text", "")),
            snippet=str(data.get("snippet", "")),
            official_tags=list(data.get("official_tags", []) or []),
            threshold_tags=list(data.get("threshold_tags", []) or []),
            matched_rules=list(data.get("matched_rules", []) or []),
            is_super_deal=bool(data.get("is_super_deal", False)),
            is_fast_lane=bool(data.get("is_fast_lane", False)),
            is_price_drop=bool(data.get("is_price_drop", False)),
            previous_price=data.get("previous_price"),
            price_history_badge=str(data.get("price_history_badge", "")),
            market_ref_text=str(data.get("market_ref_text", "")),
            unit_price_text=str(data.get("unit_price_text", "")),
            merged_count=int(data.get("merged_count", 1) or 1),
            score=float(data.get("score", 0.0) or 0.0),
            source=str(data.get("source", "feed")),
            captured_at=str(data.get("captured_at", "")),
        )
