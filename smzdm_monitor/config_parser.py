from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Tuple

import requests

from .categories import SUPPORTED_CATEGORIES, normalize_mall
from .models import KeywordBranch, KeywordRule, MonitorConfig

logger = logging.getLogger(__name__)

STATUS_START_MARKER = "<!-- AUTO-STATUS-START -->"
STATUS_END_MARKER = "<!-- AUTO-STATUS-END -->"

DEFAULT_ISSUE_TITLE_HINT = "什么值得买监控配置"
DEFAULT_ISSUE_LABEL = "monitor-config"


def _strip_html_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def _extract_sections(markdown_body: str) -> Dict[str, List[str]]:
    """Split markdown into heading -> lines map using ## / ### headings."""
    cleaned = _strip_html_comments(markdown_body or "")
    sections: Dict[str, List[str]] = {}
    current_heading = ""
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        heading_match = re.match(r"^#{1,4}\s+(.+)$", line)
        if heading_match:
            current_heading = heading_match.group(1).strip()
            sections.setdefault(current_heading, [])
            continue
        if current_heading:
            sections[current_heading].append(line)
    return sections


def _find_section_lines(sections: Dict[str, List[str]], keywords: List[str]) -> List[str]:
    for heading, lines in sections.items():
        if any(kw in heading for kw in keywords):
            return lines
    return []


def _parse_checkboxes(lines: List[str]) -> List[str]:
    checked: List[str] = []
    for line in lines:
        m = re.match(r"^[-*]\s*\[([xX ])\]\s*(.+)$", line)
        if not m:
            continue
        mark, label = m.group(1), m.group(2).strip()
        if mark.lower() == "x":
            # Remove parenthetical descriptions like "大促严选模式（勾选后...）"
            clean_label = re.split(r"[（(]", label, maxsplit=1)[0].strip()
            if clean_label:
                checked.append(clean_label)
    return checked


def parse_keyword_rule(raw_line: str) -> Tuple[Optional[KeywordRule], Optional[str]]:
    """Parse one custom product monitoring rule line.

    Supported formats:
      - 咖啡豆
      - AirPods | 900
      - AirPods | 500-900
      - 固态硬盘 2TB -二手 | 400-650
      - MacBook M3 / MacBook M4 -官翻 | 5000-7000
    """
    line = re.sub(r"^[-*•]\s*", "", (raw_line or "").strip()).strip()
    if not line:
        return None, None

    min_price: Optional[float] = None
    max_price: Optional[float] = None

    if "|" in line:
        expr_part, price_part = line.split("|", 1)
        expr_part = expr_part.strip()
        price_part = price_part.strip()
        if price_part:
            parsed_range, err = _parse_price_spec(price_part)
            if err:
                return None, f"自定义规则价格格式错误「{line}」: {err}"
            min_price, max_price = parsed_range
    else:
        expr_part = line

    if not expr_part:
        return None, f"自定义规则缺少关键词「{line}」"

    raw_branches = [b.strip() for b in expr_part.split("/") if b.strip()]
    branches: List[KeywordBranch] = []
    shared_excludes: List[str] = []

    for b_idx, branch_text in enumerate(raw_branches):
        tokens = [t.strip() for t in re.split(r"\s+", branch_text) if t.strip()]
        inc: List[str] = []
        exc: List[str] = []
        for tok in tokens:
            if tok.startswith("-") and len(tok) > 1:
                exc.append(tok[1:].lower())
            else:
                inc.append(tok.lower())
        if not inc:
            return None, f"自定义规则分支缺少正向关键词「{line}」"
        # If there are multiple OR branches and trailing excludes appear on the last branch,
        # treat them as shared excludes across all branches (e.g. "M3 / M4 -二手").
        if len(raw_branches) > 1 and b_idx == len(raw_branches) - 1 and exc:
            shared_excludes.extend(exc)
            branches.append(KeywordBranch(include_terms=inc, exclude_terms=[]))
        else:
            branches.append(KeywordBranch(include_terms=inc, exclude_terms=exc))

    return (
        KeywordRule(
            raw=line,
            branches=branches,
            exclude_terms=shared_excludes,
            min_price=min_price,
            max_price=max_price,
        ),
        None,
    )


def _parse_price_spec(spec: str) -> Tuple[Tuple[Optional[float], Optional[float]], Optional[str]]:
    cleaned = spec.replace("元", "").replace("¥", "").replace("￥", "").strip()
    # Range: 500-900 or 500~900
    m_range = re.match(r"^(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)$", cleaned)
    if m_range:
        low, high = float(m_range.group(1)), float(m_range.group(2))
        if low > high:
            return (None, None), f"最低价({low})大于最高价({high})"
        return (low, high), None

    # Min only: 500+
    m_min = re.match(r"^(\d+(?:\.\d+)?)\+$", cleaned)
    if m_min:
        return (float(m_min.group(1)), None), None

    # Max only: 900 or <=900
    m_max = re.match(r"^(?:<=|≤)?\s*(\d+(?:\.\d+)?)$", cleaned)
    if m_max:
        return (None, float(m_max.group(1))), None

    return (None, None), f"无法识别「{spec}」，请用如 900 或 500-900"


def _parse_quiet_hours(val: str) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    m = re.match(r"^(\d{1,2}):(\d{2})\s*[-~～]\s*(\d{1,2}):(\d{2})$", val.strip())
    if not m:
        return None
    sh, sm, eh, em = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None
    return (sh, sm), (eh, em)


def _parse_clock_time(val: str) -> Optional[Tuple[int, int]]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", val.strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return (hh, mm)


def parse_issue_config(markdown_body: str) -> MonitorConfig:
    """Parse pinned GitHub Issue markdown into a validated MonitorConfig."""
    cfg = MonitorConfig()
    sections = _extract_sections(markdown_body)

    # 1. Mode switches
    mode_checked = _parse_checkboxes(_find_section_lines(sections, ["模式开关", "模式"]))
    cfg.promo_strict_mode = any("大促" in item for item in mode_checked)

    # 2. Monitored categories
    cat_lines = _find_section_lines(sections, ["监控品类", "品类", "类型"])
    checked_cats = _parse_checkboxes(cat_lines)
    valid_cats: List[str] = []
    for cat in checked_cats:
        if cat in SUPPORTED_CATEGORIES:
            valid_cats.append(cat)
        else:
            # Fuzzy prefix match
            matched = next((c for c in SUPPORTED_CATEGORIES if cat in c or c in cat), None)
            if matched and matched not in valid_cats:
                valid_cats.append(matched)
            else:
                cfg.parse_warnings.append(f"未知品类已忽略: {cat}")
    cfg.categories = valid_cats

    # 3. Platforms (empty = all)
    platform_lines = _find_section_lines(sections, ["电商平台", "平台筛选", "平台"])
    checked_platforms = _parse_checkboxes(platform_lines)
    cfg.platforms = [normalize_mall(p) for p in checked_platforms]

    # 4. Custom multi-product keyword rules
    kw_lines = _find_section_lines(sections, ["自定义多商品", "自定义", "关键词", "必看"])
    for raw_line in kw_lines:
        if not raw_line or raw_line.startswith("---"):
            continue
        if not re.match(r"^[-*•]\s+", raw_line):
            continue
        rule, err = parse_keyword_rule(raw_line)
        if err:
            cfg.parse_warnings.append(err)
        elif rule:
            cfg.keyword_rules.append(rule)

    # 5. Global block words
    block_lines = _find_section_lines(sections, ["全局屏蔽", "屏蔽词", "排除词"])
    block_words: List[str] = []
    for raw_line in block_lines:
        cleaned = re.sub(r"^[-*•]\s*", "", raw_line).strip()
        if not cleaned or cleaned.startswith("---"):
            continue
        for token in re.split(r"[,，、;；]+", cleaned):
            tok = token.strip().lower()
            if tok and tok not in block_words:
                block_words.append(tok)
    cfg.block_words = block_words

    # 6. Advanced parameters
    param_lines = _find_section_lines(sections, ["高级参数", "筛选参数", "参数"])
    for raw_line in param_lines:
        cleaned = re.sub(r"^[-*•]\s*", "", raw_line).strip()
        if not cleaned or cleaned.startswith("---"):
            continue
        m = re.match(r"^([^:：]+)\s*[:：]\s*(.+)$", cleaned)
        if not m:
            continue
        key, val = m.group(1).strip(), m.group(2).strip()
        try:
            if "自定义" in key and "值率" in key:
                num = float(val.replace("%", "").strip())
                if 0 <= num <= 100:
                    cfg.custom_min_worthy_rate = num
                else:
                    cfg.parse_warnings.append(f"自定义最低值率超出范围(0-100): {val}")
            elif "自定义" in key and "值数" in key:
                cfg.custom_min_worthy_count = max(0, int(val))
            elif "自定义" in key and "评论" in key:
                cfg.custom_min_comment_count = max(0, int(val))
            elif "值率" in key:
                num = float(val.replace("%", "").strip())
                if 0 <= num <= 100:
                    cfg.min_worthy_rate = num
                else:
                    cfg.parse_warnings.append(f"最低值率超出范围(0-100): {val}")
            elif "值数" in key:
                cfg.min_worthy_count = max(0, int(val))
            elif "评论" in key:
                cfg.min_comment_count = max(0, int(val))
            elif "最低价格" in key or "低价过滤" in key:
                if val.lower() in ("关闭", "无", "none", "off"):
                    cfg.min_price_hard_floor = 0.0
                else:
                    price_num = re.search(r"(\d+(?:\.\d+)?)", val)
                    if price_num:
                        cfg.min_price_hard_floor = max(0.0, float(price_num.group(1)))
                    else:
                        cfg.parse_warnings.append(f"最低价格格式错误: {val}")
            elif "时效" in key or "小时内" in key:
                hours_num = re.search(r"(\d+)", val)
                if hours_num:
                    cfg.max_age_hours = max(1, min(72, int(hours_num.group(1))))
                else:
                    cfg.parse_warnings.append(f"最大时效格式错误: {val}")
            elif "早报" in key and "上限" in key:
                cfg.morning_digest_limit = max(1, min(50, int(val)))
            elif ("晚报" in key or "复盘" in key) and "上限" in key:
                cfg.evening_recap_limit = max(1, min(30, int(val)))
            elif ("晚报" in key or "复盘" in key) and ("时间" in key or "时段" in key or "开关" in key):
                if val.lower() in ("关闭", "无", "none", "off", "0", "否"):
                    cfg.evening_recap_time = None
                else:
                    parsed_et = _parse_clock_time(val)
                    if parsed_et:
                        cfg.evening_recap_time = parsed_et
                    else:
                        cfg.parse_warnings.append(f"晚报复盘时间格式错误: {val}")
            elif "汇总上限" in key or "常规汇总" in key:
                cfg.digest_limit = max(1, min(40, int(val)))
            elif "免打扰" in key:
                if val in ("关闭", "无", "none", "off", "0"):
                    cfg.quiet_start = (0, 0)
                    cfg.quiet_end = (0, 0)
                else:
                    parsed_qh = _parse_quiet_hours(val)
                    if parsed_qh:
                        cfg.quiet_start, cfg.quiet_end = parsed_qh
                    else:
                        cfg.parse_warnings.append(f"免打扰时段格式错误: {val}")
        except ValueError:
            cfg.parse_warnings.append(f"参数「{key}」数值解析失败: {val}")

    return cfg


def render_updated_issue_body(original_body: str, status_text: str) -> str:
    """Replace or append the auto-updated status section in the pinned Issue body."""
    block = f"{STATUS_START_MARKER}\n{status_text.strip()}\n{STATUS_END_MARKER}"
    pattern = re.compile(
        re.escape(STATUS_START_MARKER) + r".*?" + re.escape(STATUS_END_MARKER),
        flags=re.DOTALL,
    )
    if pattern.search(original_body):
        return pattern.sub(block, original_body, count=1)
    sep = "\n\n---\n" if original_body.strip() else ""
    return f"{original_body.rstrip()}{sep}{block}\n"


class GitHubIssueClient:
    """Minimal GitHub REST API client to read and update the pinned config Issue."""

    def __init__(self, repo: str, token: str, session: Optional[requests.Session] = None):
        self.repo = repo
        self.token = token
        self.session = session or requests.Session()
        self.base_url = f"https://api.github.com/repos/{repo}"

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def find_config_issue_number(self, explicit_number: Optional[int] = None) -> int:
        if explicit_number and explicit_number > 0:
            return explicit_number

        # 1. Search by label first
        resp = self.session.get(
            f"{self.base_url}/issues",
            headers=self._headers,
            params={"state": "open", "labels": DEFAULT_ISSUE_LABEL, "per_page": 5},
            timeout=15,
        )
        resp.raise_for_status()
        issues = resp.json()
        if issues:
            return int(issues[0]["number"])

        # 2. Fallback: search open issues by title hint
        resp = self.session.get(
            f"{self.base_url}/issues",
            headers=self._headers,
            params={"state": "open", "per_page": 30},
            timeout=15,
        )
        resp.raise_for_status()
        for issue in resp.json():
            if "pull_request" in issue:
                continue
            title = str(issue.get("title", ""))
            if DEFAULT_ISSUE_TITLE_HINT in title or "监控配置" in title:
                return int(issue["number"])

        raise RuntimeError(
            "未找到配置 Issue：请新建一个标题包含「什么值得买监控配置」或带有 `monitor-config` 标签的 Issue，"
            "或在仓库变量中设置 CONFIG_ISSUE_NUMBER。"
        )

    def fetch_issue(self, issue_number: int) -> Tuple[int, str]:
        resp = self.session.get(
            f"{self.base_url}/issues/{issue_number}",
            headers=self._headers,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return int(data["number"]), str(data.get("body") or "")

    def update_issue_status(self, issue_number: int, original_body: str, status_text: str) -> None:
        new_body = render_updated_issue_body(original_body, status_text)
        if new_body == original_body:
            return
        resp = self.session.patch(
            f"{self.base_url}/issues/{issue_number}",
            headers=self._headers,
            json={"body": new_body},
            timeout=15,
        )
        resp.raise_for_status()
