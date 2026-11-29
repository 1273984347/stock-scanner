# 前端风格变体（2026-11-28）

> 第一轮四个方向（TradingView 路线）已按用户反馈全部否决。
> 本轮改以 **Apple Human Interface Guidelines** 为参照重做（规范原文为公有 HIG 文档，未随仓分发）。
> 共同约束：纯黑白灰 + 涨跌红绿两套 + 主题三选项（深色 / 浅色 / 跟随系统）。
> 全部为自包含单文件，双击即开（无需起服务）。

## 本轮两个 Apple 方向

| 文件 | 方向 | 信息架构 | 适合场景 |
|:--|:--|:--|:--|
| `variant-e-apple-stocks.html` | **E · Apple Stocks 式** | 侧栏分组 → 大标题区 → 观察列表卡片网格 → 持仓表；右侧检查器 | 看板式浏览，关注「有什么」 |
| `variant-f-apple-numbers.html` | **F · Apple Numbers 式** | 公式栏 → 冻结表头数据表 → 底部汇总条；右侧格式检查器 | 表格优先，适合排序筛选核对 |

## 沿用的规范（Apple HIG 原文依据）

| HIG 文档 | 采纳的规则 |
|:--|:--|
| `materials.md` | Liquid Glass 只用于**控件与导航层**（工具栏/侧栏），内容层用实色 |
| `color.md` | 强调色用系统蓝 `#007AFF`（暗色 `#0A84FF`）；涨跌红绿是**独立语义色**，不与强调色混用 |
| `dark-mode.md` | 暗色**不是亮色反转**：背景更深 `#000`、前景更亮 `#FFF`，中间层用 `#1C1C1E`/`#2C2C2E` |
| `layout.md` | 内容分层靠**留白与容器形状**（大圆角卡片），不靠描边；重要的靠对齐与分组 |
| `buttons.md` | 按钮有按压态（`:active` 缩放）、≥44pt 命中区；每视图最多 1–2 个显著按钮 |
| `sidebars.md` | 侧栏用分组标题（扫描/组合/风险/记录）+ 可折叠 |
| `toolbars.md` | 工具栏控制项分组、避免过密、减少着色控件 |
| `segmented-controls.md` | 时间周期/主题用**分段控件**（等宽段 + 选中段浮起），不用多个按钮 |
| `tab-bars.md` | 导航标签带文字说明 |
| `accessibility.md` | 不单靠颜色区分（涨跌同时有符号与数值）、焦点环可见 |

## 配色口径

| | 深色 | 浅色 |
|:--|:--|:--|
| 底 / 面板 / 分组 | `#000000` / `#1C1C1E` / `#2C2C2E` | `#F2F2F7` / `#FFFFFF` / `#FFFFFF` |
| 文字四级 label | `#FFFFFF` / 60% / 30% / 18% | `#000000` / 60% / 30% / 18% |
| 强调（系统蓝） | `#0A84FF` | `#007AFF` |
| 涨 / 跌（A股） | `#FF453A` / `#30D158` | `#FF3B30` / `#34C759` |
| 涨 / 跌（国际） | `#30D158` / `#FF453A` | `#34C759` / `#FF3B30` |
| Liquid Glass | `rgba(28,28,30,.72)` + blur 20px | `rgba(255,255,255,.72)` + blur 20px |

字体：SF Pro 栈（`-apple-system` → `SF Pro Text/Display` → `Segoe UI` → `PingFang SC` → `Microsoft YaHei`），
数字用 SF Mono / 系统等宽栈 + `tabular-nums` 保证纵向对齐。

## 源码与构建

- `scripts/ui/apple-tokens.css` —— Apple 令牌层（三主题 + 涨跌双色 + 字体栈）
- `scripts/ui/apple-components.css` —— Apple 组件层（Liquid Glass、分段控件、按钮、侧栏、列表、表格）
- `scripts/ui/vE.css|vE.html|vE.js` —— E 变体专属
- `scripts/ui/vF.css|vF.html|vF.js` —— F 变体专属
- `scripts/ui/build_apple.mjs` —— 构建（`node scripts/ui/build_apple.mjs`）

## 第一轮四个方向（已被否决，保留供对照）

| 文件 | 方向 |
|:--|:--|
| `signal-deck.html` | 信号台 Signal Deck（决策流程轴 + 阈值仪表带） |
| `variant-b-daily-brief.html` | 盘后日报 Daily Brief（章节叙事） |
| `variant-c-scan-matrix.html` | 扫描矩阵 Matrix（高密度大表） |
| `variant-d-cockpit.html` | 驾驶舱 Cockpit（大读数块 + 并排视图） |

> 本轮 E/F 两个变体同样为**独立设计稿**（内置 mock 数据，取自 stock-scanner 实测读数）。
> 真实前端 `static/` 的改造是另一条线，见 `docs/plans/2026-11-28-frontend-tradingview-upgrade.md`。