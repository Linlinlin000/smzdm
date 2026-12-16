from __future__ import annotations

import html
import logging
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from .categories import (
    FAXIAN_CATEGORY_IDS,
    classify_category,
    extract_official_tags,
    extract_threshold_tags,
    normalize_mall,
    parse_price_value,
)
from .models import Deal, KeywordRule

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))

WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://faxian.smzdm.com/",
}

WXAPP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Mobile/15E148 MicroMessenger/8.0.47 NetType/WIFI Language/zh_CN"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://servicewechat.com/wx2df2586e0fc28236/devtools/page-frame.html",
}

EXPIRED_PATTERNS = [
    r'"article_is_sold_out"\s*:\s*(?:1|"1"|true)',
    r'"article_is_timeout"\s*:\s*(?:1|"1"|true)',
    r'class=["\'][^"\']*(?:sold-out|time-out|out-of-stock|icon-shouqing|icon-guoqi)[^"\']*["\']',
    r"(?:已售罄|已过期|已失效|卖光了|优惠已结束|商品已下架|活动已结束)",
]


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().replace(",", "")
    if not s:
        return default
    # Handle Chinese units like 1.2k / 1.2万
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kKwW万]?)$", s)
    if m:
        num = float(m.group(1))
        unit = m.group(2).lower()
        if unit == "k":
            return int(num * 1000)
        if unit in ("w", "万"):
            return int(num * 10000)
        return int(num)
    m_digits = re.search(r"(\d+)", s)
    return int(m_digits.group(1)) if m_digits else default


def _normalize_url(url: str, article_id: str = "") -> str:
    u = (url or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = "https://www.smzdm.com" + u
    if not u and article_id:
        u = f"https://www.smzdm.com/p/{article_id}/"
    return u


def _normalize_image_url(url: str) -> str:
    u = (url or "").strip()
    if u.startswith("//"):
        return "https:" + u
    return u


def _extract_article_id(item: Dict[str, Any], url: str = "") -> str:
    for key in ("article_id", "id", "articleId", "yh_id"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    if url:
        m = re.search(r"/p/(\d+)", url)
        if m:
            return m.group(1)
    return ""


def _strip_html_tags(text: str) -> str:
    if not text:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def _extract_raw_category(item: Dict[str, Any]) -> str:
    for key in (
        "top_category",
        "article_top_category",
        "category_name",
        "article_category",
        "cate_name",
    ):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            title = val.get("title") or val.get("name")
            if title:
                return str(title).strip()
        if isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, dict):
                title = first.get("title") or first.get("name")
                if title:
                    return str(title).strip()
            elif isinstance(first, str) and first.strip():
                return first.strip()
    gtm = item.get("gtm")
    if isinstance(gtm, dict):
        for key in ("cates_str", "cate_name", "category"):
            val = gtm.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_raw_tags(item: Dict[str, Any]) -> List[str]:
    tags: List[str] = []
    for key in ("article_tag", "tag", "tags", "article_type_name", "article_channel_name"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            tags.append(val.strip())
        elif isinstance(val, list):
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    tags.append(entry.strip())
                elif isinstance(entry, dict):
                    name = entry.get("name") or entry.get("title")
                    if name:
                        tags.append(str(name).strip())
    if _to_int(item.get("article_is_jx")) == 1 or str(item.get("article_channel_id", "")) == "1":
        tags.append("精选")
    return tags


def parse_json_item(item: Dict[str, Any], source: str = "feed", now_iso: str = "") -> Optional[Deal]:
    """Convert one SMZDM JSON record from any known endpoint into a Deal."""
    if not isinstance(item, dict):
        return None

    # Skip already expired or sold-out records (covers both wxapp string flags & faxian int flags)
    for out_key in ("article_is_sold_out", "article_is_timeout", "is_out", "is_timeout"):
        val = item.get(out_key)
        if val is None or isinstance(val, bool) and not val:
            continue
        sval = str(val).strip().lower()
        if sval and sval not in ("0", "false", "none", "null"):
            return None
    status_name = str(item.get("article_status_name") or item.get("stock_status_name") or "")
    if any(mark in status_name for mark in ("售罄", "过期", "失效", "已结束", "无货")):
        return None

    raw_url = str(
        item.get("article_url")
        or item.get("article_wap_url")
        or item.get("url")
        or ""
    )
    article_id = _extract_article_id(item, raw_url)
    title = _strip_html_tags(str(item.get("article_title") or item.get("title") or ""))
    if not article_id or not title:
        return None

    price_text = _strip_html_tags(
        str(
            item.get("article_price")
            or item.get("price")
            or item.get("digital_price")
            or item.get("article_subtitle")
            or ""
        )
    )
    if price_text.startswith(("过期", "售罄", "已过期", "已售罄")):
        return None
    price_value = parse_price_value(price_text, title)
    if not price_text and price_value is not None:
        price_text = f"¥{price_value:g}"

    mall = _strip_html_tags(
        str(
            item.get("article_mall")
            or item.get("mall")
            or (item.get("gtm", {}).get("mall") if isinstance(item.get("gtm"), dict) else "")
            or ""
        )
    )
    if (
        mall == "什么值得买"
        and price_value is None
        and any(k in title for k in ("评论有奖", "征集", "有奖活动", "晒单有奖", "征稿"))
    ):
        return None
    normalized_mall = normalize_mall(mall)

    snippet = _strip_html_tags(
        str(item.get("article_content") or item.get("article_referrals") or item.get("content") or "")
    )[:200]
    raw_category = _extract_raw_category(item)
    category = classify_category(raw_category, title, snippet)

    # faxian.smzdm.com uses `article_rating` for worthy votes; wxapp uses `article_worthy`
    raw_worthy = (
        item.get("article_worthy")
        if item.get("article_worthy") is not None
        else (
            item.get("article_rating")
            if item.get("article_rating") is not None
            else item.get("worthy")
        )
    )
    worthy = _to_int(raw_worthy)
    unworthy = _to_int(item.get("article_unworthy") if "article_unworthy" in item else item.get("unworthy"))
    comments = _to_int(item.get("article_comment") if "article_comment" in item else item.get("comment"))
    collections = _to_int(
        item.get("article_collection") if "article_collection" in item else item.get("collection")
    )

    pub_ts = _to_int(
        item.get("publish_date_lt")
        or item.get("timesort")
        or item.get("article_timesort")
        or item.get("pubdate_ts")
    )
    if pub_ts > 10**11:  # milliseconds or SMZDM timesort with extra digits
        pub_ts = int(str(pub_ts)[:10])

    pub_date_text = _strip_html_tags(
        str(item.get("article_format_date") or item.get("article_display_date") or item.get("article_date") or "")
    )
    if not pub_date_text and pub_ts > 0:
        pub_date_text = datetime.fromtimestamp(pub_ts, tz=CST).strftime("%m-%d %H:%M")

    image_url = _normalize_image_url(
        str(
            item.get("article_pic_url")
            or item.get("article_pic")
            or item.get("article_img")
            or item.get("pic")
            or item.get("pic_url")
            or ""
        )
    )

    raw_tags = _extract_raw_tags(item)
    official_tags = extract_official_tags(raw_tags, title, price_text, snippet)
    threshold_tags = extract_threshold_tags(title, price_text, snippet)

    return Deal(
        article_id=article_id,
        title=title,
        price_text=price_text or "查看详情",
        price_value=price_value,
        mall=mall or normalized_mall,
        normalized_mall=normalized_mall,
        category=category,
        raw_category=raw_category,
        url=_normalize_url(raw_url, article_id),
        image_url=image_url,
        worthy=worthy,
        unworthy=unworthy,
        comments=comments,
        collections=collections,
        pub_timestamp=pub_ts,
        pub_date_text=pub_date_text,
        snippet=snippet,
        official_tags=official_tags,
        threshold_tags=threshold_tags,
        source=source,
        captured_at=now_iso or datetime.now(CST).isoformat(timespec="seconds"),
    )


def parse_rss_xml(xml_text: str, now_iso: str = "") -> List[Deal]:
    """Parse SMZDM RSS XML feed as an emergency fallback source."""
    deals: List[Deal] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning("RSS XML 解析失败: %s", exc)
        return deals

    for item_el in root.findall(".//item"):
        title = _strip_html_tags(item_el.findtext("title") or "")
        link = (item_el.findtext("link") or "").strip()
        desc = _strip_html_tags(item_el.findtext("description") or "")
        article_id = _extract_article_id({}, link)
        if not article_id or not title:
            continue
        price_value = parse_price_value(title, desc)
        price_text = f"¥{price_value:g}" if price_value is not None else "查看详情"
        # Extract image from description HTML if present
        raw_desc = item_el.findtext("description") or ""
        img_m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_desc)
        image_url = _normalize_image_url(img_m.group(1)) if img_m else ""
        category = classify_category("", title, desc)
        deals.append(
            Deal(
                article_id=article_id,
                title=title,
                price_text=price_text,
                price_value=price_value,
                mall="什么值得买",
                normalized_mall="其他",
                category=category,
                raw_category="RSS",
                url=_normalize_url(link, article_id),
                image_url=image_url,
                worthy=0,
                unworthy=0,
                comments=0,
                collections=0,
                snippet=desc[:200],
                official_tags=extract_official_tags(["精选"], title, price_text, desc),
                threshold_tags=extract_threshold_tags(title, price_text, desc),
                source="rss",
                captured_at=now_iso or datetime.now(CST).isoformat(timespec="seconds"),
            )
        )
    return deals


def parse_search_html(html_text: str, query: str = "", now_iso: str = "") -> List[Deal]:
    """Fallback HTML parser for search.smzdm.com search results."""
    deals: List[Deal] = []
    if not html_text:
        return deals

    blocks = re.split(r'<li[^>]+class=["\'][^"\']*feed-row-wide[^"\']*["\'][^>]*>', html_text)
    for block in blocks[1:]:
        link_m = re.search(r'href=["\'](https?:)?//www\.smzdm\.com/p/(\d+)/?["\']', block)
        if not link_m:
            continue
        article_id = link_m.group(2)

        # Skip sold-out or expired search cards
        if any(re.search(pat, block, flags=re.IGNORECASE) for pat in EXPIRED_PATTERNS):
            continue

        title_m = re.search(
            r'class=["\'][^"\']*feed-block-title[^"\']*["\'][^>]*>.*?<a[^>]*>(.*?)</a>',
            block,
            flags=re.DOTALL,
        )
        title = _strip_html_tags(title_m.group(1)) if title_m else ""
        if not title:
            alt_m = re.search(r'title=["\']([^"\']+)["\']', block)
            title = html.unescape(alt_m.group(1)).strip() if alt_m else ""
        if not title:
            continue

        price_m = re.search(r'class=["\'][^"\']*z-highlight[^"\']*["\'][^>]*>(.*?)</', block, flags=re.DOTALL)
        price_text = _strip_html_tags(price_m.group(1)) if price_m else ""
        price_value = parse_price_value(price_text, title)
        if not price_text and price_value is not None:
            price_text = f"¥{price_value:g}"

        mall_m = re.search(r'class=["\'][^"\']*feed-block-extras[^"\']*["\'][^>]*>.*?<span[^>]*>(.*?)</span>', block, flags=re.DOTALL)
        mall = _strip_html_tags(mall_m.group(1)) if mall_m else ""
        normalized_mall = normalize_mall(mall)

        img_m = re.search(r'<img[^>]+(?:data-original|src)=["\']([^"\']+)["\']', block)
        image_url = _normalize_image_url(img_m.group(1)) if img_m else ""

        worthy_m = re.search(r'data-type=["\']worthy["\'][^>]*>.*?<span[^>]*>(\d+)</span>', block, flags=re.DOTALL)
        unworthy_m = re.search(r'data-type=["\']unworthy["\'][^>]*>.*?<span[^>]*>(\d+)</span>', block, flags=re.DOTALL)
        comment_m = re.search(r'class=["\'][^"\']*feed-btn-comment[^"\']*["\'][^>]*>.*?(\d+)', block, flags=re.DOTALL)

        worthy = _to_int(worthy_m.group(1)) if worthy_m else 0
        unworthy = _to_int(unworthy_m.group(1)) if unworthy_m else 0
        comments = _to_int(comment_m.group(1)) if comment_m else 0

        category = classify_category("", title, "")
        deals.append(
            Deal(
                article_id=article_id,
                title=title,
                price_text=price_text or "查看详情",
                price_value=price_value,
                mall=mall or normalized_mall,
                normalized_mall=normalized_mall,
                category=category,
                raw_category=f"search:{query}",
                url=f"https://www.smzdm.com/p/{article_id}/",
                image_url=image_url,
                worthy=worthy,
                unworthy=unworthy,
                comments=comments,
                official_tags=extract_official_tags([], title, price_text, ""),
                threshold_tags=extract_threshold_tags(title, price_text, ""),
                source="search_html",
                captured_at=now_iso or datetime.now(CST).isoformat(timespec="seconds"),
            )
        )
    return deals


class SmzdmScraper:
    """Multi-source SMZDM deal fetcher with fallback and availability checks."""

    def __init__(
        self,
        session: Optional[requests.Session] = None,
        timeout: int = 12,
        delay_seconds: float = 1.5,
        max_retries: int = 2,
    ):
        self.session = session or requests.Session()
        self.timeout = timeout
        self.delay_seconds = delay_seconds
        self.max_retries = max_retries
        self.last_expired_ids: set[str] = set()

    def _get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> requests.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    headers=headers or WEB_HEADERS,
                    timeout=self.timeout,
                )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(self.delay_seconds * (attempt + 1) * 2)
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self.delay_seconds * (attempt + 1) * 2)
        raise RuntimeError(f"请求失败 {url}: {last_exc}")

    def _extract_rows_from_payload(self, payload: Any) -> List[Dict[str, Any]]:
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                return [r for r in data if isinstance(r, dict)]
            if isinstance(data, dict):
                for key in ("rows", "list", "items", "articles"):
                    val = data.get(key)
                    if isinstance(val, list):
                        return [r for r in val if isinstance(r, dict)]
            for key in ("rows", "list", "items"):
                val = payload.get(key)
                if isinstance(val, list):
                    return [r for r in val if isinstance(r, dict)]
        return []

    def fetch_faxian_feed(self, filter_code: str, pages: int = 2, source_name: str = "faxian") -> List[Deal]:
        deals: List[Deal] = []
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        for page in range(1, pages + 1):
            resp = self._get(
                "https://faxian.smzdm.com/json_more",
                params={"filter": filter_code, "page": page},
                headers=WEB_HEADERS,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"faxian 状态码异常: {resp.status_code}")
            body_head = resp.text[:400].lower()
            if "captcha" in body_head or "x-waf" in str(resp.headers).lower():
                raise RuntimeError("faxian_waf_rate_limited")
            payload = resp.json()
            rows = self._extract_rows_from_payload(payload)
            for row in rows:
                deal = parse_json_item(row, source=source_name, now_iso=now_iso)
                if deal:
                    deals.append(deal)
            if page < pages and self.delay_seconds > 0:
                time.sleep(self.delay_seconds)
        return deals

    def fetch_wxapp_list(
        self,
        keyword: str = "",
        category_name: str = "",
        order: str = "time",
        day: str = "",
        feed_type: str = "youhui",
        offset: int = 0,
        limit: int = 40,
    ) -> List[Deal]:
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        params: Dict[str, Any] = {
            "f": "wxapp",
            "wxapp": "zdmapp",
            "order": order,
            "offset": offset,
            "limit": limit,
        }
        if feed_type:
            params["type"] = feed_type
        if keyword:
            params["keyword"] = keyword
        if category_name:
            params["category_name"] = category_name
        if day:
            params["day"] = day
        resp = self._get("https://api.smzdm.com/v1/list", params=params, headers=WXAPP_HEADERS)
        if resp.status_code != 200:
            raise RuntimeError(f"api.smzdm.com 状态码异常: {resp.status_code}")
        payload = resp.json()
        rows = self._extract_rows_from_payload(payload)
        source_name = "search_api" if keyword else f"wxapp_{order}"
        deals: List[Deal] = []
        for r in rows:
            # Track expired/sold-out IDs observed in live feeds so morning digest can drop them without WAF
            aid = _extract_article_id(r, str(r.get("article_url") or ""))
            if aid:
                for out_key in ("article_is_sold_out", "article_is_timeout", "is_out", "is_timeout"):
                    val = r.get(out_key)
                    sval = str(val).strip().lower() if val is not None else ""
                    if sval and sval not in ("0", "false", "none", "null"):
                        self.last_expired_ids.add(aid)
                        break
            d = parse_json_item(r, source=source_name, now_iso=now_iso)
            if d:
                if category_name and d.category == "其他":
                    d.category = category_name
                deals.append(d)
        return deals

    def fetch_homepage_feed(self) -> List[Deal]:
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        resp = self._get(
            "https://www.smzdm.com/homepage/json_more",
            params={"p": 1, "past_num": 30},
            headers={**WEB_HEADERS, "Referer": "https://www.smzdm.com/"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"homepage 状态码异常: {resp.status_code}")
        payload = resp.json()
        rows = self._extract_rows_from_payload(payload)
        # Filter out community articles (non-numeric IDs or channel_id=11)
        deals: List[Deal] = []
        for row in rows:
            aid = str(row.get("article_id") or "")
            if not aid.isdigit():
                continue
            deal = parse_json_item(row, source="homepage", now_iso=now_iso)
            if deal:
                deals.append(deal)
        return deals

    def fetch_rss_feed(self) -> List[Deal]:
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        resp = self._get(
            "https://feed.smzdm.com/",
            headers={
                "User-Agent": WEB_HEADERS["User-Agent"],
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(f"RSS 状态码异常: {resp.status_code}")
        return parse_rss_xml(resp.text, now_iso=now_iso)

    def fetch_search_html(self, keyword: str) -> List[Deal]:
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        url = f"https://search.smzdm.com/?c=faxian&s={quote(keyword)}&v=b&mx_v=b"
        resp = self._get(
            url,
            headers={
                "User-Agent": WEB_HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://search.smzdm.com/",
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(f"search HTML 状态码异常: {resp.status_code}")
        return parse_search_html(resp.text, query=keyword, now_iso=now_iso)

    def fetch_site_deals(
        self, categories: Optional[List[str]] = None
    ) -> Tuple[List[Deal], List[str]]:
        """Fetch today's hot site-wide & per-category deals via WAF-free wxapp API, with fallbacks."""
        collected: Dict[str, Deal] = {}
        errors: List[str] = []
        succeeded = 0

        # Source 1 (Primary, GitHub Actions WAF-free):
        # 全站今日好价热榜 (2页) + 刚刚蹿升的最新好价 (1页) + 每个勾选品类的专属今日热榜
        wxapp_jobs: List[Tuple[str, Dict[str, Any]]] = [
            ("wxapp_hot_p1", {"order": "hot", "day": "1", "offset": 0, "limit": 50}),
            ("wxapp_hot_p2", {"order": "hot", "day": "1", "offset": 50, "limit": 50}),
            ("wxapp_recent", {"order": "time", "offset": 0, "limit": 50}),
        ]
        for cat in categories or []:
            wxapp_jobs.append(
                (
                    f"wxapp_hot_{cat}",
                    {"order": "hot", "day": "1", "category_name": cat, "offset": 0, "limit": 30},
                )
            )

        for idx, (job_name, kwargs) in enumerate(wxapp_jobs):
            if idx > 0 and self.delay_seconds > 0:
                time.sleep(min(self.delay_seconds, 0.5))
            try:
                batch = self.fetch_wxapp_list(**kwargs)
                if batch:
                    succeeded += 1
                    for d in batch:
                        self._merge_raw_deal(collected, d)
            except Exception as exc:
                logger.warning("抓取 %s 失败: %s", job_name, exc)
                errors.append(f"{job_name}: {exc}")

        # Source 2 (Fallback): faxian 3h hot feed if wxapp yielded too few deals
        if len(collected) < 10:
            try:
                batch = self.fetch_faxian_feed("h2s0t0f0c5", pages=2, source_name="faxian_3h_hot")
                if batch:
                    succeeded += 1
                    for d in batch:
                        self._merge_raw_deal(collected, d)
            except Exception as exc:
                logger.warning("抓取 faxian_3h_hot 失败: %s", exc)
                errors.append(f"faxian_3h_hot: {exc}")

        # Source 3: Homepage fallback
        if len(collected) < 10:
            try:
                batch = self.fetch_homepage_feed()
                if batch:
                    succeeded += 1
                    for d in batch:
                        self._merge_raw_deal(collected, d)
            except Exception as exc:
                logger.warning("抓取 homepage 失败: %s", exc)
                errors.append(f"homepage: {exc}")

        # Source 4: RSS emergency fallback
        if not collected:
            try:
                batch = self.fetch_rss_feed()
                if batch:
                    succeeded += 1
                    for d in batch:
                        self._merge_raw_deal(collected, d)
            except Exception as exc:
                logger.warning("抓取 RSS 失败: %s", exc)
                errors.append(f"rss: {exc}")

        if succeeded == 0 and not collected:
            logger.error("所有全站数据源均抓取失败: %s", "; ".join(errors))
        return list(collected.values()), errors

    def fetch_keyword_deals(self, rules: List[KeywordRule], max_queries: int = 60) -> Tuple[List[Deal], List[str]]:
        """Actively search SMZDM for each custom product keyword rule."""
        queries: List[str] = []
        for rule in rules:
            for q in rule.search_queries:
                if q not in queries:
                    queries.append(q)
                if len(queries) >= max_queries:
                    break
            if len(queries) >= max_queries:
                break

        collected: Dict[str, Deal] = {}
        errors: List[str] = []

        for idx, query in enumerate(queries):
            if idx > 0 and self.delay_seconds > 0:
                time.sleep(min(self.delay_seconds, 0.8))
            fetched = False
            try:
                batch = self.fetch_wxapp_list(keyword=query, order="time", day="1", limit=20)
                fetched = True
                for d in batch:
                    self._merge_raw_deal(collected, d)
            except Exception as exc:
                logger.warning("关键词 API 搜索「%s」失败，尝试网页降级: %s", query, exc)
                errors.append(f"search_api({query}): {exc}")

            if not fetched:
                try:
                    batch = self.fetch_search_html(query)
                    for d in batch:
                        self._merge_raw_deal(collected, d)
                except Exception as exc:
                    logger.warning("关键词网页搜索「%s」失败: %s", query, exc)
                    errors.append(f"search_html({query}): {exc}")

        return list(collected.values()), errors

    def fetch_keyword_market_ref(
        self,
        deal: Deal,
        rule: KeywordRule,
        now_ts: Optional[int] = None,
    ) -> str:
        """Query SMZDM's last-30-day posts for a matched custom keyword to provide market price context."""
        queries = rule.search_queries
        if not queries:
            return ""
        ts = int(now_ts if now_ts is not None else time.time())
        cutoff_30d = ts - 30 * 86400

        try:
            # Query without day=1 to collect recent 30-day historical posts for price benchmarking
            rows = self.fetch_wxapp_list(keyword=queries[0], order="time", day="", limit=25)
        except Exception as exc:
            logger.debug("查询近30天行情参考失败 (%s): %s", queries[0], exc)
            return ""

        prices: List[float] = []
        min_bound = rule.min_price if rule.min_price is not None else 0.0
        max_bound = rule.max_price * 1.5 if rule.max_price is not None else float("inf")

        for item in rows:
            if item.price_value is None or item.price_value <= 0:
                continue
            if item.pub_timestamp > 0 and item.pub_timestamp < cutoff_30d:
                continue
            if item.price_value < min_bound or item.price_value > max_bound:
                continue
            # Ensure historical sample shares at least one branch exclude guard (avoid accessories)
            text = f"{item.title} {item.snippet}".lower()
            if any(exc in text for exc in rule.exclude_terms):
                continue
            if any(
                any(exc in text for exc in br.exclude_terms)
                for br in rule.branches
            ):
                continue
            prices.append(item.price_value)

        if len(prices) < 2:
            return ""

        min_p = min(prices)
        med_p = round(statistics.median(prices), 1)
        med_str = str(int(med_p)) if med_p == int(med_p) else f"{med_p:.1f}"
        min_str = str(int(min_p)) if min_p == int(min_p) else f"{min_p:.1f}"
        ref = f"📊 近30天同类参考：最低¥{min_str}｜中位¥{med_str}（{len(prices)}条）"
        if deal.price_value is not None and deal.price_value <= min_p:
            ref = f"🏆 追平/刷新近30天同类最低！{ref}"
        return ref

    def check_deal_available(self, deal: Deal) -> Tuple[bool, str]:
        """Re-check whether a buffered night deal is still available (not expired/sold-out)."""
        if not deal.url:
            return True, "no_url"
        try:
            resp = self._get(
                deal.url,
                headers={
                    "User-Agent": WEB_HEADERS["User-Agent"],
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Referer": "https://www.smzdm.com/",
                },
            )
            if resp.status_code == 404:
                return False, "http_404"
            if resp.status_code != 200:
                # Fail-open on transient blocks/errors so valid deals aren't falsely dropped
                return True, f"check_skipped_status_{resp.status_code}"
            body = resp.text
            if "captcha" in body[:500].lower() or "x-waf" in str(resp.headers).lower():
                return True, "waf_rate_limited"
            for pat in EXPIRED_PATTERNS:
                if re.search(pat, body, flags=re.IGNORECASE):
                    return False, "expired_or_sold_out"
            return True, "available"
        except Exception as exc:
            logger.debug("复查商品 %s 状态失败(按有效放行): %s", deal.article_id, exc)
            return True, "check_skipped_error"

    def filter_available_deals(self, deals: List[Deal], max_checks: int = 25) -> Tuple[List[Deal], int]:
        """Verify top buffered deals before morning digest; returns (valid_deals, expired_count)."""
        valid: List[Deal] = []
        expired_count = 0
        waf_blocked = False
        for idx, deal in enumerate(deals):
            # Fast-path: drop immediately if already observed as expired/sold-out in today's wxapp feed
            if deal.article_id in self.last_expired_ids:
                expired_count += 1
                logger.info("早报校验剔除已失效商品(API标记): [%s] %s", deal.article_id, deal.title)
                continue
            if waf_blocked or idx >= max_checks:
                valid.append(deal)
                continue
            if idx > 0 and self.delay_seconds > 0:
                time.sleep(min(self.delay_seconds, 0.4))
            ok, reason = self.check_deal_available(deal)
            if reason == "waf_rate_limited":
                waf_blocked = True
                logger.info("详情页触发频控，跳过剩余网页复查（仍保留 API 失效过滤结果）")
                valid.append(deal)
            elif ok:
                valid.append(deal)
            else:
                expired_count += 1
                logger.info("早报校验剔除已失效商品: [%s] %s (%s)", deal.article_id, deal.title, reason)
        return valid, expired_count

    @staticmethod
    def _merge_raw_deal(target: Dict[str, Deal], incoming: Deal) -> None:
        existing = target.get(incoming.article_id)
        if not existing:
            target[incoming.article_id] = incoming
            return
        # Keep richer metadata when same article appears across multiple feeds
        if incoming.worthy > existing.worthy:
            existing.worthy = incoming.worthy
            existing.unworthy = incoming.unworthy
        if incoming.comments > existing.comments:
            existing.comments = incoming.comments
        if incoming.collections > existing.collections:
            existing.collections = incoming.collections
        if not existing.image_url and incoming.image_url:
            existing.image_url = incoming.image_url
        if not existing.pub_date_text and incoming.pub_date_text:
            existing.pub_date_text = incoming.pub_date_text
        if incoming.pub_timestamp > existing.pub_timestamp:
            existing.pub_timestamp = incoming.pub_timestamp
        if existing.category == "其他" and incoming.category != "其他":
            existing.category = incoming.category
        existing.is_super_deal = existing.is_super_deal or incoming.is_super_deal
        existing.is_price_drop = existing.is_price_drop or incoming.is_price_drop
        if existing.previous_price is None:
            existing.previous_price = incoming.previous_price
        for rule in incoming.matched_rules:
            if rule not in existing.matched_rules:
                existing.matched_rules.append(rule)
        for tag in incoming.official_tags:
            if tag not in existing.official_tags:
                existing.official_tags.append(tag)
        for tag in incoming.threshold_tags:
            if tag not in existing.threshold_tags:
                existing.threshold_tags.append(tag)
