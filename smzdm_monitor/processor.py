from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

from .categories import OFFICIAL_SUPER_MARKERS, extract_unit_price_text
from .models import Deal, KeywordRule, MonitorConfig
from .state import StateStore, normalize_dedup_url

TITLE_NOISE_PATTERNS = [
    r"\[[^\]]*\]",
    r"【[^】]*】",
    r"\([^)]*\)",
    r"（[^）]*）",
    r"(?:¥|￥)\s*\d+(?:\.\d+)?",
    r"\d+(?:\.\d+)?\s*(?:元|块)",
    r"(?:京东|天猫|淘宝|拼多多|苏宁|唯品会|亚马逊|抖音|自营|旗舰店|官方|百亿补贴|包邮|凑单|拍\d+件|折合|历史低价|绝对值|神价|好价|券后|到手价|领券|立减|满减|plus|88vip)",
]


@dataclass
class ProcessStats:
    total_fetched: int = 0
    stale_filtered: int = 0
    blocked_count: int = 0
    platform_filtered: int = 0
    scope_filtered: int = 0
    duplicate_filtered: int = 0
    quality_filtered: int = 0
    merged_duplicates: int = 0
    selected_digest: int = 0
    selected_high_priority: int = 0


@dataclass
class ProcessResult:
    digest_deals: List[Deal] = field(default_factory=list)
    high_priority_deals: List[Deal] = field(default_factory=list)
    stats: ProcessStats = field(default_factory=ProcessStats)


def match_keyword_rule(deal: Deal, rule: KeywordRule) -> bool:
    """Check whether a deal satisfies a custom multi-product KeywordRule."""
    text = f"{deal.title} {deal.snippet} {deal.mall}".lower()

    # 1. Shared exclude terms
    if any(exc in text for exc in rule.exclude_terms):
        return False

    # 2. Price bounds (min_price blocks cheap accessories like cases/cables!)
    if rule.min_price is not None or rule.max_price is not None:
        if deal.price_value is None:
            return False
        if rule.min_price is not None and deal.price_value < rule.min_price:
            return False
        if rule.max_price is not None and deal.price_value > rule.max_price:
            return False

    # 3. OR branches (at least one branch matches all includes & no excludes)
    for branch in rule.branches:
        if all(inc in text for inc in branch.include_terms) and not any(
            exc in text for exc in branch.exclude_terms
        ):
            return True

    return False


def is_super_deal(deal: Deal) -> bool:
    """Determine if a deal qualifies as a rare site-wide super deal worthy of a standalone alert."""
    if deal.worthy_rate >= 92.0 and deal.worthy >= 150:
        return True
    has_super_tag = any(tag in OFFICIAL_SUPER_MARKERS for tag in deal.official_tags)
    if has_super_tag and deal.worthy >= 60:
        return True
    return False


def compute_score(deal: Deal) -> float:
    """Composite pure-rule score balancing worthy ratio, interaction volume, and badges."""
    engagement = deal.worthy * 1.5 + deal.comments * 1.2 + deal.collections * 0.8
    base = (deal.worthy_rate / 100.0) * math.log1p(max(0.0, engagement))
    bonus = 0.0
    if any(tag in OFFICIAL_SUPER_MARKERS for tag in deal.official_tags):
        bonus += 1.5
    elif deal.official_tags:
        bonus += 0.6
    if deal.matched_rules:
        bonus += 2.5
    if deal.is_price_drop:
        bonus += 0.8
    if deal.merged_count > 1:
        bonus += min(1.0, 0.3 * (deal.merged_count - 1))
    return round(base + bonus, 4)


def normalize_title_for_similarity(title: str) -> str:
    text = (title or "").lower()
    for pat in TITLE_NOISE_PATTERNS:
        text = re.sub(pat, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[^\w\u4e00-\u9fff]+", "", text)
    return text.strip()


def _bigram_jaccard(a: str, b: str) -> float:
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    union = sa | sb
    return len(sa & sb) / len(union) if union else 0.0


def titles_are_similar(title_a: str, title_b: str, price_a: Optional[float], price_b: Optional[float]) -> bool:
    """Detect multiple posts referring to the same product deal."""
    norm_a = normalize_title_for_similarity(title_a)
    norm_b = normalize_title_for_similarity(title_b)
    if len(norm_a) < 5 or len(norm_b) < 5:
        return False

    # Avoid merging genuinely different tiers/capacities priced far apart
    if price_a is not None and price_b is not None and max(price_a, price_b) > 0:
        diff_ratio = abs(price_a - price_b) / max(price_a, price_b)
        if diff_ratio > 0.35:
            return False

    seq_ratio = SequenceMatcher(None, norm_a, norm_b).ratio()
    if seq_ratio >= 0.68:
        return True
    jaccard = _bigram_jaccard(norm_a, norm_b)
    return jaccard >= 0.60


def _pick_better_deal(a: Deal, b: Deal) -> Tuple[Deal, Deal]:
    """Return (winner, loser) when merging two posts of the same product."""
    # Prefer lower price when price differs noticeably (>3%)
    if a.price_value is not None and b.price_value is not None and max(a.price_value, b.price_value) > 0:
        if abs(a.price_value - b.price_value) / max(a.price_value, b.price_value) > 0.03:
            return (a, b) if a.price_value < b.price_value else (b, a)
    # Otherwise prefer higher score / engagement
    key_a = (bool(a.matched_rules), a.score, a.worthy, a.comments)
    key_b = (bool(b.matched_rules), b.score, b.worthy, b.comments)
    return (a, b) if key_a >= key_b else (b, a)


def merge_similar_deals(deals: List[Deal]) -> Tuple[List[Deal], int]:
    """Group and merge multiple爆料 of the same item, keeping the best price/heat."""
    if len(deals) <= 1:
        return deals, 0

    representatives: List[Deal] = []
    merged_away = 0

    for deal in deals:
        matched_idx: Optional[int] = None
        for idx, rep in enumerate(representatives):
            if titles_are_similar(rep.title, deal.title, rep.price_value, deal.price_value):
                matched_idx = idx
                break

        if matched_idx is None:
            representatives.append(deal)
        else:
            merged_away += 1
            rep = representatives[matched_idx]
            winner, loser = _pick_better_deal(rep, deal)
            winner.merged_count = rep.merged_count + deal.merged_count
            winner.is_super_deal = rep.is_super_deal or deal.is_super_deal
            winner.is_fast_lane = rep.is_fast_lane or deal.is_fast_lane
            winner.is_price_drop = rep.is_price_drop or deal.is_price_drop
            if winner.previous_price is None:
                winner.previous_price = loser.previous_price
            if not winner.price_history_badge:
                winner.price_history_badge = loser.price_history_badge
            if not winner.unit_price_text:
                winner.unit_price_text = loser.unit_price_text
            for r in loser.matched_rules:
                if r not in winner.matched_rules:
                    winner.matched_rules.append(r)
            for tag in loser.official_tags:
                if tag not in winner.official_tags:
                    winner.official_tags.append(tag)
            winner.score = compute_score(winner)
            representatives[matched_idx] = winner

    return representatives, merged_away


def is_fast_lane_deal(deal: Deal, config: MonitorConfig) -> bool:
    """Detect rapidly surging '神车' deals so they push immediately without waiting for full comments."""
    # Never let items below low_price_threshold or min_price_hard_floor bypass via fast lane
    floor = max(config.low_price_threshold, config.min_price_hard_floor)
    if floor > 0 and deal.price_value is not None and deal.price_value < floor:
        return False

    if deal.worthy >= 40 and deal.worthy_rate >= 90.0:
        return True
    if deal.collections >= 60 and deal.worthy_rate >= 88.0:
        return True
    has_super_tag = any(tag in OFFICIAL_SUPER_MARKERS for tag in deal.official_tags)
    if has_super_tag and deal.worthy >= 25 and deal.worthy_rate >= 88.0:
        return True
    return False


def passes_quality_gate(deal: Deal, config: MonitorConfig) -> bool:
    """Check whether a deal meets the smart tiered 10-min real-time push rules.

    - Custom keyword rules: exempt from site-wide min_price_hard_floor, but must pass
      the balanced reputation gate: (worthy >= 5 OR comments >= 5) AND worthy_rate >= 75%.
    - Hard min_price_hard_floor (default 20 RMB): drop general site-wide deals below it.
    - Tier 1 (< 10 RMB 白菜区, when hard floor < 10): comments >= 60 AND worthy_rate >= 90%.
    - Fast Lane (神车快车道, >= max(10, hard_floor)): worthy >= 40 & >= 90%, OR collections >= 60 & >= 88%,
      OR official 绝对值/历史低价 & worthy >= 25 & >= 88%.
    - Tier 2 (>= 300 RMB 高价值大件区): (comments >= 12 OR worthy >= 15) AND worthy_rate >= 85%
      (stricter in promo_strict_mode).
    - Tier 3 (standard tier): comments >= 25 AND worthy >= 15 AND worthy_rate >= 82%.
    """
    if deal.matched_rules:
        req_rate = config.custom_min_worthy_rate
        req_worthy = config.custom_min_worthy_count
        req_comments = config.custom_min_comment_count
        if req_rate <= 0 and req_worthy <= 0 and req_comments <= 0:
            return True
        has_engagement = (
            (req_worthy <= 0 and req_comments <= 0)
            or (req_worthy > 0 and deal.worthy >= req_worthy)
            or (req_comments > 0 and deal.comments >= req_comments)
        )
        return has_engagement and deal.worthy_rate >= req_rate

    if (
        config.min_price_hard_floor > 0
        and deal.price_value is not None
        and deal.price_value < config.min_price_hard_floor
    ):
        return False

    # Tier 1: < 10 RMB strict gate (only reached when user lowers min_price_hard_floor below 10)
    if (
        config.low_price_threshold > 0
        and deal.price_value is not None
        and deal.price_value < config.low_price_threshold
    ):
        req_comments = max(config.effective_min_comment_count, config.low_price_min_comments)
        req_rate = max(config.effective_min_worthy_rate, config.low_price_min_worthy_rate)
        return deal.comments >= req_comments and deal.worthy_rate >= req_rate

    # Fast lane: surging hot deals don't wait for full comment threshold
    if is_fast_lane_deal(deal, config):
        deal.is_fast_lane = True
        return True

    # Tier 2: >= 300 RMB big-ticket items (appliances / digital / furniture have fewer comments naturally)
    if (
        config.high_price_threshold > 0
        and deal.price_value is not None
        and deal.price_value >= config.high_price_threshold
    ):
        min_cmt = config.high_price_min_comments * 2 if config.promo_strict_mode else config.high_price_min_comments
        min_w = config.high_price_min_worthy * 2 if config.promo_strict_mode else config.high_price_min_worthy
        min_rate = max(config.effective_min_worthy_rate, config.high_price_min_worthy_rate)
        return deal.worthy_rate >= min_rate and (deal.comments >= min_cmt or deal.worthy >= min_w)

    # Tier 3: standard items (default 20 ~ 299 RMB)
    if deal.comments < config.effective_min_comment_count:
        return False
    if config.effective_min_worthy_count > 0 and deal.worthy < config.effective_min_worthy_count:
        return False
    if deal.worthy_rate < config.effective_min_worthy_rate:
        return False
    return True


def process_deals(
    raw_deals: List[Deal],
    config: MonitorConfig,
    state: StateStore,
    digest_limit: Optional[int] = None,
    max_high_priority: int = 3,
    now_ts: Optional[int] = None,
    skip_dedup: bool = False,
    max_age_hours: int = 24,
) -> ProcessResult:
    """Run full pure-rule filtering, freshness check, dedup, price-drop detection, merging, and ranking."""
    stats = ProcessStats(total_fetched=len(raw_deals))
    candidates: List[Deal] = []

    effective_now = int(now_ts if now_ts is not None else time.time())
    max_age_seconds = max_age_hours * 3600 if max_age_hours > 0 else 0

    allowed_categories = set(config.categories)
    allowed_platforms = set(config.platforms)
    seen_batch_urls: set[str] = set()

    for deal in raw_deals:
        # 0. Freshness gate: drop stale deals older than max_age_hours (e.g. 1-month-old search hits)
        if max_age_seconds > 0 and deal.pub_timestamp > 0:
            if effective_now - deal.pub_timestamp > max_age_seconds:
                stats.stale_filtered += 1
                continue

        # 0b. Intra-batch duplicate link guard
        norm_url = normalize_dedup_url(deal.url)
        if norm_url and norm_url in seen_batch_urls:
            stats.duplicate_filtered += 1
            continue

        full_text = f"{deal.title} {deal.mall} {deal.snippet}".lower()

        # 1. Global block words
        if any(bw in full_text for bw in config.block_words):
            stats.blocked_count += 1
            continue

        # 2. Platform filter (if user selected specific platforms)
        if allowed_platforms and deal.normalized_mall not in allowed_platforms:
            stats.platform_filtered += 1
            continue

        # 3. Custom keyword rules matching
        matched_rules = [rule.display_label for rule in config.keyword_rules if match_keyword_rule(deal, rule)]
        deal.matched_rules = matched_rules

        # 4. Scope check: either matches custom keyword rule OR in checked categories
        in_category = deal.category in allowed_categories
        if not matched_rules and not in_category:
            stats.scope_filtered += 1
            continue

        # 5. Strict 14-day article_id + normalized URL dedup
        if not skip_dedup:
            is_dup, is_drop, prev_price = state.check_duplicate(deal, now_ts=effective_now)
            if is_dup:
                stats.duplicate_filtered += 1
                continue
            if is_drop:
                deal.is_price_drop = True
                deal.previous_price = prev_price

        # 6. Super deal flag, quality gate, 90-day history badge, and unit price
        deal.is_super_deal = is_super_deal(deal)
        if not passes_quality_gate(deal, config):
            stats.quality_filtered += 1
            continue

        if not deal.price_history_badge:
            deal.price_history_badge = state.evaluate_price_history(deal)
        if not deal.unit_price_text:
            deal.unit_price_text = extract_unit_price_text(deal.title, deal.price_value, deal.price_text)

        if norm_url:
            seen_batch_urls.add(norm_url)
        deal.score = compute_score(deal)
        candidates.append(deal)

    # 7. Merge similar deals (same product reported by multiple users)
    merged_deals, merged_away = merge_similar_deals(candidates)
    stats.merged_duplicates = merged_away

    # 8. Sort by priority: custom keyword match -> big price drop -> fast lane / super deal -> score
    merged_deals.sort(
        key=lambda d: (bool(d.matched_rules), d.is_price_drop, d.is_fast_lane or d.is_super_deal, d.score, d.comments),
        reverse=True,
    )

    limit = digest_limit if digest_limit is not None else config.digest_limit
    digest_deals = merged_deals[:limit]

    # 9. High-priority individual alert candidates (capped at max_high_priority)
    high_priority_candidates = [d for d in merged_deals if d.matched_rules or d.is_super_deal]
    high_priority_deals = high_priority_candidates[:max_high_priority]

    stats.selected_digest = len(digest_deals)
    stats.selected_high_priority = len(high_priority_deals)

    return ProcessResult(
        digest_deals=digest_deals,
        high_priority_deals=high_priority_deals,
        stats=stats,
    )
