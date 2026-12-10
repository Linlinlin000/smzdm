from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

SUPPORTED_CATEGORIES: List[str] = [
    "电脑数码",
    "家用电器",
    "食品生鲜",
    "日用百货",
    "服饰鞋包",
    "个护化妆",
    "运动户外",
    "家居家装",
    "母婴用品",
    "图书音像",
    "玩模乐器",
    "办公设备",
    "生活充值",
]

# Empirically verified SMZDM faxian category filter IDs (used in filter=h2s0t0f{id}c5)
FAXIAN_CATEGORY_IDS: Dict[str, str] = {
    "电脑数码": "163",
    "家用电器": "27",
    "食品生鲜": "95",
    "日用百货": "1515",
    "服饰鞋包": "57",
    "个护化妆": "113",
    "运动户外": "191",
    "家居家装": "37",
    "母婴用品": "75",
    "图书音像": "7",
}

# Raw SMZDM category names / keyword hints -> canonical top-level category
CATEGORY_KEYWORDS: Dict[str, List[str]] = {
    "电脑数码": [
        "电脑数码", "手机", "数码", "电脑", "笔记本", "平板", "ipad", "iphone",
        "macbook", "airpods", "耳机", "音响", "音箱", "相机", "镜头", "键盘",
        "鼠标", "显示器", "固态硬盘", "ssd", "内存条", "显卡", "cpu", "主板",
        "路由器", "nas", "充电宝", "充电器", "数据线", "移动硬盘", "u盘", "手表",
        "手环", "switch", "ps5", "xbox", "掌机", "投影仪", "微单", "无人机",
    ],
    "家用电器": [
        "家用电器", "大家电", "小家电", "厨房电器", "生活电器", "空调", "冰箱",
        "洗衣机", "烘干机", "电视", "扫地机", "洗地机", "吸尘器", "除螨仪",
        "空气净化器", "净水器", "电饭煲", "微波炉", "烤箱", "空气炸锅", "咖啡机",
        "吹风机", "电动牙刷", "剃须刀", "按摩仪", "电风扇", "取暖器", "加湿器",
        "除湿机", "热水器", "油烟机", "燃气灶", "洗碗机", "破壁机", "豆浆机",
    ],
    "食品生鲜": [
        "食品生鲜", "食品", "生鲜", "零食", "饮料", "牛奶", "酸奶", "咖啡",
        "茶叶", "白酒", "啤酒", "红酒", "葡萄酒", "水果", "苹果", "车厘子",
        "牛肉", "猪肉", "鸡肉", "海鲜", "大米", "食用油", "面粉", "方便面",
        "螺蛳粉", "坚果", "巧克力", "饼干", "面包", "火腿", "调味", "酱油",
        "矿泉水", "茶饮", "冻干", "燕麦", "蜂蜜", "肉干", "卤味", "水产",
    ],
    "日用百货": [
        "日用百货", "百货", "抽纸", "卷纸", "湿巾", "洗衣液", "洗衣凝珠",
        "洗洁精", "垃圾袋", "保鲜膜", "牙膏", "洗手液", "清洁剂", "拖把",
        "衣架", "收纳", "保温杯", "雨伞", "电池", "插线板", "消毒液", "驱蚊",
        "洁厕", "棉柔巾", "卫生巾", "宠物", "猫粮", "狗粮", "猫砂",
    ],
    "服饰鞋包": [
        "服饰鞋包", "男装", "女装", "鞋靴", "箱包", "羽绒服", "冲锋衣", "卫衣",
        "t恤", "衬衫", "牛仔裤", "休闲裤", "外套", "风衣", "毛衣", "针织衫",
        "内衣", "内裤", "袜子", "运动鞋", "跑鞋", "板鞋", "皮鞋", "靴子",
        "凉鞋", "拖鞋", "双肩包", "斜挎包", "行李箱", "拉杆箱", "帽子", "围巾",
        "腰带", "眼镜", "太阳镜", "首饰", "黄金", "项链",
    ],
    "个护化妆": [
        "个护化妆", "美妆", "护肤", "洗发水", "护发素", "沐浴露", "洗面奶",
        "面霜", "乳液", "精华", "面膜", "防晒", "口红", "粉底", "卸妆",
        "香水", "护手霜", "身体乳", "爽肤水", "眼霜", "剃须泡沫", "润唇膏",
    ],
    "运动户外": [
        "运动户外", "户外", "健身", "跑步", "骑行", "自行车", "露营", "帐篷",
        "睡袋", "登山", "徒步", "瑜伽", "哑铃", "跳绳", "羽毛球", "篮球",
        "足球", "游泳", "滑雪", "钓鱼", "渔具", "运动服", "速干衣", "蛋白粉",
    ],
    "家居家装": [
        "家居家装", "家具", "家纺", "床垫", "四件套", "被子", "枕头", "窗帘",
        "灯具", "吸顶灯", "台灯", "沙发", "餐桌", "书桌", "人体工学椅", "电竞椅",
        "智能门锁", "花洒", "马桶", "水龙头", "锅具", "炒锅", "不粘锅", "刀具",
        "餐具", "五金", "电钻", "工具箱",
    ],
    "母婴用品": [
        "母婴用品", "母婴", "奶粉", "纸尿裤", "拉拉裤", "奶瓶", "辅食", "童装",
        "童鞋", "婴儿车", "安全座椅", "孕产", "益智", "绘本", "宝宝", "儿童",
    ],
    "图书音像": [
        "图书音像", "图书", "书籍", "小说", "教材", "词典", "漫画", "杂志",
        "电子书", "唱片", "黑胶", "文具", "钢笔", "笔记本子", "kindle",
    ],
    "玩模乐器": [
        "玩模乐器", "乐高", "lego", "积木", "手办", "盲盒", "模型", "高达",
        "玩具", "桌游", "吉他", "电钢琴", "电子琴", "尤克里里", "古筝", "动漫",
    ],
    "办公设备": [
        "办公设备", "打印机", "墨盒", "硒鼓", "碎纸机", "扫描仪", "投影幕布",
        "办公椅", "a4纸", "复印纸", "标签机", "白板", "计算器", "考勤机",
    ],
    "生活充值": [
        "生活充值", "金融", "话费", "流量", "会员", "vip", "视频会员", "腾讯视频",
        "爱奇艺", "优酷", "b站大会员", "qq音乐", "网易云", "百度网盘", "wps",
        "京东plus", "饿了么", "美团", "肯德基", "麦当劳", "星巴克", "瑞幸",
        "代金券", "电影票", "加油卡", "电费", "旅游", "机票", "酒店", "门票",
        "礼品卡", "立减金", "信用卡", "云闪付",
    ],
}

MALL_ALIASES: List[Tuple[str, List[str]]] = [
    ("京东", ["京东", "jd.com", "jd", "京喜"]),
    ("天猫", ["天猫", "tmall"]),
    ("淘宝", ["淘宝", "taobao", "聚划算"]),
    ("拼多多", ["拼多多", "pdd", "百亿补贴"]),
    ("唯品会", ["唯品会", "vip.com"]),
    ("网易严选", ["网易严选", "严选"]),
    ("亚马逊", ["亚马逊", "amazon"]),
    ("抖音", ["抖音", "douyin"]),
    ("苏宁", ["苏宁", "suning"]),
    ("考拉", ["考拉", "kaola"]),
    ("小红书", ["小红书"]),
    ("小米有品", ["小米有品", "有品"]),
    ("山姆", ["山姆"]),
    ("盒马", ["盒马"]),
]

THRESHOLD_TAG_RULES: List[Tuple[str, List[str]]] = [
    ("⚠️ 需凑单", ["凑单", "跨店满减", "满减凑", "一起下单", "合并付款", "满300减", "满200减"]),
    ("⚠️ 需拍多件", ["拍2", "拍3", "拍4", "拍5", "任选2", "任选3", "任选4", "买2", "买3", "2件起", "3件起", "折合", "单件低至", "每件"]),
    ("⚠️ 限Plus/88VIP", ["plus", "88vip", "省钱卡", "黑卡会员", "超级会员专享"]),
    ("⚠️ 限地区", ["限地区", "部分地区", "仅限", "限京津冀", "限江浙沪", "限广东", "限北京", "限上海", "限浙江", "限江苏"]),
    ("⚠️ 需领券", ["领券", "补贴券", "神券", "首购礼金", "砸金蛋", "直播间", "消费券", "叠加券", "下拉详情", "淘金币"]),
]

OFFICIAL_SUPER_MARKERS = ["绝对值", "历史低价", "神价", "历史新低", "好价神车"]
OFFICIAL_FEATURED_MARKERS = ["精选", "好价精选", "绝对值", "历史低价", "神价", "历史新低", "编辑推荐"]


def normalize_mall(mall: str) -> str:
    """Normalize mall string to canonical Chinese platform name."""
    raw = (mall or "").strip()
    if not raw:
        return "其他"
    lower = raw.lower()
    for canonical, aliases in MALL_ALIASES:
        if any(alias in lower for alias in aliases):
            return canonical
    return raw


VIRTUAL_COUPON_TITLE_MARKERS = [
    "外卖红包", "百亿餐补", "外卖福利", "超市卡", "立减金", "概率弹窗领",
    "话费充值", "流量包", "视频会员", "大会员", "代金券", "满减券天天领",
]


def classify_category(raw_category: str, title: str = "", snippet: str = "") -> str:
    """Map raw SMZDM category and title text to a supported top-level category."""
    title_lower = (title or "").lower()
    # 0. Route recurring digital coupons / food-delivery red packets to 生活充值
    if any(marker in title_lower for marker in VIRTUAL_COUPON_TITLE_MARKERS):
        return "生活充值"

    raw = (raw_category or "").strip()
    raw_lower = raw.lower()

    # 1. Exact or direct substring match on raw_category first
    for canonical in SUPPORTED_CATEGORIES:
        if canonical == raw or canonical in raw:
            return canonical
    for canonical, keywords in CATEGORY_KEYWORDS.items():
        if raw_lower and any(kw in raw_lower for kw in keywords[:6]):
            return canonical

    # 2. Fall back to title + snippet keyword scoring
    haystack = f"{raw} {title} {snippet}".lower()
    best_cat = "其他"
    best_hits = 0
    for canonical, keywords in CATEGORY_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in haystack)
        if hits > best_hits:
            best_hits = hits
            best_cat = canonical
    return best_cat


def extract_threshold_tags(title: str, price_text: str = "", snippet: str = "") -> List[str]:
    """Extract purchase condition/threshold warning badges from deal text."""
    text = f"{title} {price_text} {snippet}".lower()
    tags: List[str] = []
    for label, markers in THRESHOLD_TAG_RULES:
        if any(marker.lower() in text for marker in markers):
            tags.append(label)
    return tags


def extract_official_tags(
    raw_tags: Optional[List[str]] = None,
    title: str = "",
    price_text: str = "",
    snippet: str = "",
) -> List[str]:
    """Detect official SMZDM quality badges such as 绝对值 / 历史低价 / 精选."""
    found: List[str] = []
    pool = " ".join(raw_tags or []) + f" {title} {price_text} {snippet}"
    for marker in OFFICIAL_FEATURED_MARKERS:
        if marker in pool and marker not in found:
            found.append(marker)
    return found


def parse_price_value(price_text: str, title: str = "") -> Optional[float]:
    """Extract primary numeric RMB price from SMZDM price_text or title."""
    candidates = [price_text or "", title or ""]
    # Priority patterns: explicit currency or 元/块
    explicit_patterns = [
        r"(?:¥|￥)\s*(\d+(?:\.\d{1,2})?)",
        r"(\d+(?:\.\d{1,2})?)\s*(?:元|块|rmb)",
    ]
    for text in candidates:
        lower = text.lower()
        for pat in explicit_patterns:
            m = re.search(pat, lower)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    pass
    # Fallback: standalone number in price_text only (avoid matching model numbers in title)
    if price_text:
        m = re.search(r"(\d+(?:\.\d{1,2})?)", price_text)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    return None


def extract_unit_price_text(title: str, price_value: Optional[float], price_text: str = "") -> str:
    """Compute a concise unit-price hint (e.g. '约¥0.73/包' or '约¥18.3/斤') for multi-pack/weight deals."""
    if price_value is None or price_value <= 0:
        return ""
    # Skip if price_text already explicitly states a per-unit price (e.g. '19.9元/件')
    if re.search(r"/\s*(?:件|包|瓶|斤|盒|袋|罐|听|箱)", price_text or ""):
        return ""

    text = title or ""

    # 1. Explicit weight in 斤 (e.g. 2.4斤, 6斤)
    m_jin = re.search(r"(\d+(?:\.\d+)?)\s*斤", text)
    if m_jin:
        jin = float(m_jin.group(1))
        if 0.5 <= jin <= 200:
            return f"约¥{price_value / jin:.2f}/斤".replace(".00/", "/")

    # 2. Weight in kg / g with optional multiplier (e.g. 500g*4, 1700g, 2.5kg)
    m_kg = re.search(r"(\d+(?:\.\d+)?)\s*(?:kg|千克)(?:\s*[*×xX]\s*(\d+))?", text, flags=re.IGNORECASE)
    if m_kg:
        kg = float(m_kg.group(1)) * (int(m_kg.group(2)) if m_kg.group(2) else 1)
        jin = kg * 2.0
        if 0.8 <= jin <= 200:
            return f"约¥{price_value / jin:.2f}/斤".replace(".00/", "/")

    m_g = re.search(r"(\d+(?:\.\d+)?)\s*(?:g|克)(?:\s*[*×xX]\s*(\d+))?", text, flags=re.IGNORECASE)
    if m_g:
        grams = float(m_g.group(1)) * (int(m_g.group(2)) if m_g.group(2) else 1)
        if 400 <= grams <= 50000:
            jin = grams / 500.0
            return f"约¥{price_value / jin:.2f}/斤".replace(".00/", "/")

    # 3. Multi-pack counts (e.g. 330ml*24, 100抽*30包, 24瓶, 30盒)
    m_mult = re.search(r"[*×xX]\s*(\d+)\s*(包|瓶|罐|听|盒|袋|支|只|卷|桶|条)", text)
    if m_mult:
        cnt = int(m_mult.group(1))
        unit = m_mult.group(2)
        if 2 <= cnt <= 200:
            return f"约¥{price_value / cnt:.2f}/{unit}".replace(".00/", "/")

    m_cnt = re.search(r"(\d+)\s*(包|瓶|罐|听|盒|袋|卷|桶)(?:整箱|装)?", text)
    if m_cnt:
        cnt = int(m_cnt.group(1))
        unit = m_cnt.group(2)
        if 3 <= cnt <= 200:
            return f"约¥{price_value / cnt:.2f}/{unit}".replace(".00/", "/")

    return ""
