# 什么值得买（SMZDM）好价定时监控与微信推送

基于 **GitHub Actions + GitHub 置顶 Issue 控制台 + WxPusher** 的免服务器、免登录什么值得买账号、纯规则好价监控系统。

## 核心特性

- **零服务器 / 零 API 费用**：跑在个人 GitHub Private 私有仓库（免费额度完全够用），无需登录什么值得买账号或维护 Cookie。
- **手机端一键控制台**：通过 GitHub 置顶 Issue 的复选框随时勾选/取消全站品类、限定电商平台、一键开启「大促严选模式」，以及增删任意多条自定义商品规则；每次运行后自动在 Issue 底部更新状态回执。
- **自定义多商品精准监控**：对每条自定义商品主动发起关键词检索，支持**价格区间（防配件误报）**、组合多词、多型号 `/` 任一匹配、`-` 排除词。
- **夜间免打扰 + 08:00 晨间早报 + 21:00 今晚精选复盘**：
  - `00:00–07:59` 静默抓取并缓存夜间好价，不打扰睡眠；
  - `08:00` 发送早报前对夜间缓存做**失效/售罄二次校验**，剔除已抢光商品后合并推送；
  - `21:00` 发送**今晚精选复盘 Top 10**，汇总当日仍有效的最高价值好价（自动剔除已过期/售罄商品，方便白天错过消息时补单）。
- **防刷屏与高价值排版**：
  - 14 天文章 ID + 规范化链接双去重 + **大降价重推**（降幅 ≥ 10% 或 ≥ 50 元重新提醒）；
  - **90 天自建历史价格账本**（`🏆 90天新低` / `📉 低于90天均价` / `⚠️ 近90天曾低至`）+ 自定义商品**近 30 天同类行情参考**；
  - **神车快车道** + 按价格分档筛选（10 元以下严控、300 元以上大件放宽）；
  - **同款多爆料自动合并**（保留低价/高热度，标注 `🔥 多人爆料`）；
  - 自动折算单价（如 `约¥0.73/包`、`约¥18.33/斤`）并识别购买门槛标签（`⚠️ 需凑单 / 需拍多件 / 限Plus·88VIP / 限地区 / 需领券`）；
  - **WxPusher HTML 图文卡片**（带商品缩略图、具体商品标题与原文直达链接）；
  - 仅在连续 3 次全源抓取失败时推送告警。

---

## 5 分钟上手部署指南

### 第一步：获取 WxPusher 推送凭证（免费、免实名）

1. 打开 [WxPusher 管理后台](https://wxpusher.zjiecode.com/admin/)，使用微信扫码登录。
2. 左侧进入 **应用管理 → 新建应用**（名称随便填，如 `好价推送`），创建后复制保存 **`APP_TOKEN`**（形如 `AT_xxxx`）。
3. 进入 **关注公众号 / 绑定微信**，用你的微信扫码关注 WxPusher 公众号并获取你的 **`UID`**（形如 `UID_xxxx`）。

### 第二步：创建 GitHub Private 私有仓库并推送代码

1. 登录 GitHub，点击右上角 **New repository**，新建一个 **Private（私有）** 仓库（例如 `smzdm-monitor`）。
2. 在本目录初始化并推送到你的仓库：

```bash
git init
git add .
git commit -m "feat: init smzdm deal monitor"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

### 第三步：配置 GitHub Secrets

打开你的 GitHub 仓库 → **Settings → Secrets and variables → Actions → New repository secret**，添加以下 2 个密钥：

| Secret 名称 | 填写内容 |
| :--- | :--- |
| `WXPUSHER_APP_TOKEN` | 第一步拿到的 `AT_xxxx` |
| `WXPUSHER_UIDS` | 第一步拿到的 `UID_xxxx`（支持逗号分隔填多个 UID 同步推给家人） |

> 可选：如果仓库里有多个 Issue，可在 **Variables** 中添加 `CONFIG_ISSUE_NUMBER` 指定 Issue 编号；不填则自动识别带 `monitor-config` 标签或标题含 `什么值得买监控配置` 的 Issue。

### 第四步：创建并置顶「手机端配置 Issue」

1. 打开仓库的 **Issues → New issue**，直接点击模板 **「什么值得买监控配置」→ Get started**。
2. 勾选你想监控的品类、修改自定义监控商品列表，点击 **Submit new issue**。
3. 在 Issue 页面右侧点击 **Pin issue** 将其置顶，以后在手机 GitHub App 点开即可随时修改。

### 第五步：手动测试运行

1. 打开仓库的 **Actions → SMZDM Deal Monitor → Run workflow**。
2. `run_mode` 保持默认 `normal`，点击绿色的 **Run workflow**。
3. 等待约 30 秒，微信就会收到第一条图文测试推送，同时置顶 Issue 底部会出现 `✅ 上次同步` 状态回执。之后每小时会自动运行！

---

## 自定义商品规则语法速查

在置顶 Issue 的 `## 自定义多商品监控` 下每行写一条规则：

| 示例 | 含义 |
| :--- | :--- |
| `- 咖啡豆` | 标题或摘要包含「咖啡豆」即命中 |
| `- AirPods \| 500-900` | 包含 AirPods 且价格在 500～900 元之间（自动屏蔽几十块的保护壳/贴膜） |
| `- 固态硬盘 2TB -二手 \| 400-650` | 同时包含「固态硬盘」和「2TB」，不含「二手」，且价格 400～650 元 |
| `- MacBook M3 / MacBook M4 \| 5000-7000` | 命中 M3 或 M4 任一型号，且价格 5000～7000 元 |
| `- 机械键盘 \| 300` | 包含「机械键盘」且价格 ≤ 300 元 |

---

## 本地调试与单元测试

```bash
# 运行全部单元测试
python3 -m unittest discover -s tests -v

# 本地 Dry-Run 演练（不真实推送微信，读取模板配置测试解析与抓取）
LOCAL_CONFIG_FILE=.github/ISSUE_TEMPLATE/monitor-config.md RUN_MODE=dry_run python3 -m smzdm_monitor.main
```
