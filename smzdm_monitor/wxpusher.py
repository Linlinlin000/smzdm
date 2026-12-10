from __future__ import annotations

import html
import logging
from collections import OrderedDict
from typing import Dict, List, Optional

import requests

from .models import Deal, MonitorConfig

logger = logging.getLogger(__name__)

WXPUSHER_SEND_URL = "https://wxpusher.zjiecode.com/api/send/message"
MAX_SUMMARY_LEN = 96
MAX_HTML_LEN = 38000


def _esc(text: str) -> str:
    return html.escape(text or "", quote=True)


def _safe_http_url(url: str) -> str:
    u = (url or "").strip()
    if u.startswith("https://") or u.startswith("http://"):
        return u
    return ""


def _truncate_summary(text: str) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= MAX_SUMMARY_LEN:
        return cleaned
    return cleaned[: MAX_SUMMARY_LEN - 1] + "…"


def _render_badge(text: str, bg: str, color: str) -> str:
    return (
        f'<span style="display:inline-block;padding:1px 6px;margin:2px 4px 2px 0;'
        f'border-radius:4px;font-size:11px;line-height:1.4;background:{bg};color:{color};">'
        f"{_esc(text)}</span>"
    )


def _render_deal_card(deal: Deal, index: Optional[int] = None) -> str:
    safe_url = _safe_http_url(deal.url)
    safe_img = _safe_http_url(deal.image_url)

    prefix = f"{index}. " if index is not None else ""
    title_html = (
        f'<a href="{_esc(safe_url)}" style="color:#1f2329;text-decoration:none;font-weight:600;'
        f'font-size:14px;line-height:1.4;">{_esc(prefix + deal.title)}</a>'
        if safe_url
        else f'<span style="color:#1f2329;font-weight:600;font-size:14px;line-height:1.4;">{_esc(prefix + deal.title)}</span>'
    )

    badges: List[str] = []
    if deal.matched_rules:
        badges.append(_render_badge("🎯 " + " / ".join(deal.matched_rules[:2]), "#fff1f0", "#cf1322"))
    if deal.is_price_drop:
        prev = f"原¥{deal.previous_price:g}" if deal.previous_price is not None else ""
        badges.append(_render_badge(f"📉 {prev}大降价", "#e6f7ff", "#0958d9"))
    if deal.price_history_badge:
        if deal.price_history_badge.startswith("🏆"):
            badges.append(_render_badge(deal.price_history_badge, "#f6ffed", "#237804"))
        elif deal.price_history_badge.startswith("📉"):
            badges.append(_render_badge(deal.price_history_badge, "#e6f4ff", "#0958d9"))
        else:
            badges.append(_render_badge(deal.price_history_badge, "#fffbe6", "#ad6800"))
    if deal.is_fast_lane and not deal.matched_rules:
        badges.append(_render_badge("⚡ 神车快车道", "#fff2e8", "#d4380d"))
    elif deal.is_super_deal:
        badges.append(_render_badge("🔥 全站神价", "#fff2e8", "#d4380d"))
    if deal.merged_count > 1:
        badges.append(_render_badge(f"🔥 多人爆料({deal.merged_count}条)", "#fff7e6", "#d46b08"))
    for tag in deal.official_tags[:2]:
        badges.append(_render_badge(f"⭐ {tag}", "#f6ffed", "#389e0d"))
    for tag in deal.threshold_tags:
        badges.append(_render_badge(tag, "#f5f5f5", "#595959"))

    badges_html = f'<div style="margin-top:4px;">{"".join(badges)}</div>' if badges else ""
    market_ref_html = (
        f'<div style="margin-top:4px;font-size:12px;color:#0958d9;background:#f0f5ff;'
        f'padding:3px 7px;border-radius:4px;display:inline-block;">{_esc(deal.market_ref_text)}</div>'
        if deal.market_ref_text
        else ""
    )

    meta_parts: List[str] = []
    if deal.worthy and deal.unworthy:
        meta_parts.append(f"👍 {deal.worthy_rate:.0f}%值 ({deal.worthy}值/{deal.unworthy}不值)")
    elif deal.worthy:
        meta_parts.append(f"👍 {deal.worthy}值")
    if deal.comments:
        meta_parts.append(f"💬 {deal.comments}评")
    if deal.collections:
        meta_parts.append(f"⭐ {deal.collections}藏")
    if deal.pub_date_text:
        meta_parts.append(f"🕒 {deal.pub_date_text}")
    meta_text = " · ".join(meta_parts) if meta_parts else "最新好价"

    link_html = (
        f' · <a href="{_esc(safe_url)}" style="color:#1677ff;text-decoration:none;font-weight:500;">直达原文 →</a>'
        if safe_url
        else ""
    )

    img_cell = ""
    if safe_img:
        img_cell = (
            '<td style="width:78px;vertical-align:top;padding-right:10px;">'
            f'<a href="{_esc(safe_url or safe_img)}">'
            f'<img src="{_esc(safe_img)}" alt="" width="72" height="72" '
            'style="width:72px;height:72px;object-fit:cover;border-radius:6px;'
            'border:1px solid #f0f0f0;display:block;" />'
            "</a></td>"
        )

    mall_text = deal.mall or deal.normalized_mall
    mall_html = (
        f'<span style="color:#8c8c8c;font-size:12px;margin-left:6px;">{_esc(mall_text)}</span>'
        if mall_text
        else ""
    )

    unit_html = (
        f'<span style="color:#d46b08;font-size:12px;margin-left:5px;">({_esc(deal.unit_price_text)})</span>'
        if deal.unit_price_text
        else ""
    )

    return (
        '<div style="padding:10px 0;border-bottom:1px solid #f0f0f0;">'
        '<table role="presentation" style="width:100%;border-collapse:collapse;"><tr>'
        f"{img_cell}"
        '<td style="vertical-align:top;">'
        f"<div>{title_html}</div>"
        '<div style="margin-top:4px;">'
        f'<span style="color:#e53935;font-weight:700;font-size:15px;">{_esc(deal.price_text)}</span>'
        f"{unit_html}"
        f"{mall_html}"
        "</div>"
        f"{badges_html}"
        f"{market_ref_html}"
        f'<div style="margin-top:5px;color:#8c8c8c;font-size:12px;">{_esc(meta_text)}{link_html}</div>'
        "</td></tr></table></div>"
    )


def format_digest_html(
    deals: List[Deal],
    title: str,
    subtitle: str,
    is_morning: bool = False,
    is_evening: bool = False,
    config: Optional[MonitorConfig] = None,
    expired_filtered: int = 0,
) -> str:
    """Render a real-time, 08:00 morning, or 21:00 evening recap HTML document for WxPusher."""
    if is_morning:
        banner_bg, banner_border, banner_color = "#fff7e6", "#ffd591", "#ad4e00"
    elif is_evening:
        banner_bg, banner_border, banner_color = "#f9f0ff", "#d3adf7", "#531dab"
    else:
        banner_bg, banner_border, banner_color = "#e6f4ff", "#91caff", "#0958d9"

    parts: List[str] = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;'
        'max-width:680px;margin:0 auto;color:#1f2329;">',
        f'<div style="background:{banner_bg};border:1px solid {banner_border};border-radius:8px;'
        'padding:12px 14px;margin-bottom:12px;">',
        f'<div style="font-size:16px;font-weight:700;color:{banner_color};">{_esc(title)}</div>',
        f'<div style="font-size:12px;color:#595959;margin-top:4px;">{_esc(subtitle)}</div>',
        "</div>",
    ]

    highlighted = [d for d in deals if d.matched_rules or d.is_super_deal]
    regular = [d for d in deals if not (d.matched_rules or d.is_super_deal)]

    idx = 1
    if highlighted:
        parts.append(
            '<div style="font-size:14px;font-weight:700;color:#cf1322;background:#fff1f0;'
            'padding:6px 10px;border-radius:6px;margin:10px 0 4px;">'
            "🔥 重点命中 &amp; 全站神价</div>"
        )
        for deal in highlighted:
            parts.append(_render_deal_card(deal, index=idx))
            idx += 1

    grouped: "OrderedDict[str, List[Deal]]" = OrderedDict()
    for deal in regular:
        grouped.setdefault(deal.category or "其他", []).append(deal)

    for cat, cat_deals in grouped.items():
        parts.append(
            '<div style="font-size:14px;font-weight:700;color:#1f2329;background:#fafafa;'
            'border-left:3px solid #1677ff;padding:5px 10px;margin:12px 0 4px;">'
            f"【{_esc(cat)}】({len(cat_deals)}条)</div>"
        )
        for deal in cat_deals:
            parts.append(_render_deal_card(deal, index=idx))
            idx += 1

    footer_notes: List[str] = []
    if is_morning and expired_filtered > 0:
        footer_notes.append(f"早报前校验已自动剔除 {expired_filtered} 条已过期/售罄夜间好价")
    elif is_evening and expired_filtered > 0:
        footer_notes.append(f"复盘前校验已自动剔除 {expired_filtered} 条今日已过期/售罄好价")
    if config and config.promo_strict_mode:
        footer_notes.append("当前已开启「大促严选模式」")
    if config and config.parse_warnings:
        footer_notes.append("配置提示：" + "；".join(config.parse_warnings[:3]))

    if footer_notes:
        parts.append(
            '<div style="margin-top:12px;padding:8px 10px;background:#fafafa;border-radius:6px;'
            'font-size:12px;color:#8c8c8c;">'
            + "<br/>".join(_esc(note) for note in footer_notes)
            + "</div>"
        )

    parts.append("</div>")
    html_doc = "".join(parts)
    if len(html_doc) > MAX_HTML_LEN:
        html_doc = html_doc[: MAX_HTML_LEN - 80] + "<div>…内容过长已截断</div></div>"
    return html_doc


def format_high_priority_html(deal: Deal, timestamp_str: str) -> str:
    """Render a standalone high-priority alert card for custom keyword / super deal."""
    reason = "自定义商品命中" if deal.matched_rules else "全站超级神价"
    parts = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;'
        'max-width:680px;margin:0 auto;color:#1f2329;">',
        '<div style="background:#fff1f0;border:1px solid #ffa39e;border-radius:8px;'
        'padding:10px 14px;margin-bottom:10px;">',
        f'<div style="font-size:15px;font-weight:700;color:#cf1322;">🔥 {_esc(reason)}</div>',
        f'<div style="font-size:12px;color:#595959;margin-top:2px;">捕获时间：{_esc(timestamp_str)}</div>',
        "</div>",
        _render_deal_card(deal),
        "</div>",
    ]
    return "".join(parts)


def format_error_alert_html(consecutive_failures: int, errors: List[str], timestamp_str: str) -> str:
    err_lines = "".join(f"<li>{_esc(e)}</li>" for e in errors[:5]) or "<li>未知抓取异常</li>"
    return (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:640px;">'
        '<div style="background:#fff2e8;border:1px solid #ffbb96;border-radius:8px;padding:12px 14px;">'
        f'<div style="font-size:15px;font-weight:700;color:#d4380d;">⚠️ 什么值得买监控连续 {consecutive_failures} 次抓取失败</div>'
        f'<div style="font-size:12px;color:#595959;margin-top:4px;">时间：{_esc(timestamp_str)}</div>'
        "</div>"
        f'<ul style="font-size:13px;color:#434343;line-height:1.6;">{err_lines}</ul>'
        '<div style="font-size:12px;color:#8c8c8c;">请前往 GitHub Actions 查看运行日志；恢复后将自动重置计数。</div>'
        "</div>"
    )


class WxPusherClient:
    """WxPusher REST API client (HTML contentType=2)."""

    def __init__(
        self,
        app_token: str,
        uids: List[str],
        session: Optional[requests.Session] = None,
        dry_run: bool = False,
    ):
        self.app_token = (app_token or "").strip()
        self.uids = [u.strip() for u in uids if u and u.strip()]
        self.session = session or requests.Session()
        self.dry_run = dry_run

    def send_html(self, summary: str, html_content: str, url: Optional[str] = None) -> bool:
        safe_summary = _truncate_summary(summary)
        if self.dry_run:
            logger.info("[DRY-RUN] WxPusher 跳过真实发送 | summary=%s | len=%d", safe_summary, len(html_content))
            return True

        if not self.app_token or not self.uids:
            raise ValueError("缺少 WXPUSHER_APP_TOKEN 或 WXPUSHER_UIDS 配置")

        payload: Dict[str, object] = {
            "appToken": self.app_token,
            "content": html_content,
            "summary": safe_summary,
            "contentType": 2,
            "uids": self.uids,
        }
        if url and _safe_http_url(url):
            payload["url"] = url[:1000]

        resp = self.session.post(
            WXPUSHER_SEND_URL,
            json=payload,
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if int(data.get("code", -1)) != 1000:
            raise RuntimeError(f"WxPusher 返回失败: code={data.get('code')} msg={data.get('msg')}")
        records = data.get("data")
        if isinstance(records, list) and records:
            ok_count = 0
            failed_msgs: List[str] = []
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                rec_code = int(rec.get("code", -1))
                if rec_code == 1000:
                    ok_count += 1
                else:
                    failed_msgs.append(f"{rec.get('uid')}: code={rec_code} {rec.get('status')}")
            if failed_msgs:
                logger.warning("WxPusher 部分/全部投递失败: %s", "; ".join(failed_msgs))
            if ok_count == 0 and failed_msgs:
                raise RuntimeError("WxPusher 所有接收人投递失败: " + "; ".join(failed_msgs))
        return True
