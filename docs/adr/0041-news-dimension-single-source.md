# ADR-0041：消息面维度单一数据源与缺失显式化

- 日期：2026-12-31
- 状态：**Accepted**。实施清单见本文件 §5；证据见 `cache/model-ab/value-signals.json`（V1 红灯取证）。
- 推翻对象：三条隐性决策（见 §2.2），非推翻 `lib/scoring/scorer.py::score_news` 的既有契约。
- 证据来源：`docs/audit/first-principles-review-2026-11-29.md` §2 D2 / §3 S1；`scripts/gates/value_signal_check.py` V1 实跑；本文件 §2 源码定位。
- 关联：坑表 P-114（缺失显式化）、AGENTS.md §3.3 B1/B2、§4.5 G1–G5、§6.2；ADR-0039（资金流窗口契约，同属「缺失不得由假值冒充」族）；`scripts/gates/value_signal_check.py`（L11 候选）。

---

## 1. 问题陈述

README 与评分契约声明「消息面权重 20%」，但同一只股票经三条生产路径得到三个消息面分数，且其中两个是**无数据源支撑的硬编码**：

| 路径 | 位置 | 消息面取值 | 事实 |
|---|---|---|---|
| CLI 单股评分 | `run.py:325` | `news_score = 5.0` | 常数，注释写「用默认值（无新闻数据源时）」 |
| 主扫描评分 | `lib/strategy/steps.py:229-231` | `no_negative: True` → `score_news()` = 2.0 | 每只股票白拿 +2 分，不读任何新闻源 |
| 策略路径 | `lib/strategy/strategies.py:285-291` | `get_news_signals(code)` → `score_news()` | 读真实缓存数据，但源头 `no_negative` 恒 True |

源头在 `lib/data/news_signal.py:116`：`get_news_signals()` 无条件返回 `"no_negative": True`，没有任何「已确认无负面」的数据依据；而 `lib/scoring/scorer.py:119-136` 明确规定 `no_negative=True` 表示调用方**已确认**无负面，默认 False 才是数据缺失。

`lib/scoring/score_news` 的 P0-1 修复（见 `tests/test_scorer_p0_1.py`）只修了 `score_news` 的默认值，未收口三个上游调用方，导致「缺失显式化」在消息面域失效。L5 评分基线只锁每条链路自身数值不变、不校验跨路径语义一致，因此 1853 条测试与 L0–L10 全绿仍挡不住该缺陷。

---

## 2. Context

### 2.1 价值型判据实证（当前 HEAD `243c018`）

`python scripts/gates/value_signal_check.py --check --out cache/model-ab/value-signals.json` 判红 2 条：

```
V1 HARDCODED_NEWS_SCORE: run.py:325 news_score=5.0
V1 HARDCODED_NO_NEGATIVE: lib/strategy/steps.py:229 no_negative=True
```

V2（前瞻收益唯一口径）与 V3（本地仓 15315 样本真实前瞻收益证据）均 PASS。这是守恒门禁饱和、价值型判据为零的直接后果。

### 2.2 被推翻的三条隐性决策

| # | 隐性决策 | 为什么必须推翻 |
|---|---|---|
| D1 | 「无新闻数据时用 5.0 / 2.0 假中性」 | 与真实中性（0.0）和真实正面信号不可区分；权重 20% 的评分被常数污染 |
| D2 | 「`get_news_signals` 恒返回 `no_negative=True`」 | 违反 `score_news` 的 `no_negative=True` 契约（需显式确认），把无数据伪装成已确认 |
| D3 | 「各评分消费者可自行构造消息面输入」 | 三套口径并存，L5 只锁逐链路守恒，无法回答「同一只股票分数是否一致」 |

### 2.3 为什么本批不改 `score_news` 返回 `None`

`tests/test_scorer_p0_1.py` 与 ADR-0039 之后的设计中，`score_news()` 全默认返回 `0.0` 并 `logger.warning` 提示数据缺失。把 `score_news` 改为返回 `None`（由 `comprehensive_score` 剔除并归一其余三维）属于**评分数值口径变更**，须单独 ADR + 迁移指南 + 全量基线重建，与本批「消除假确认源头」的根因修法正交。本批保持 `score_news` 契约不变，避免一次改两套语义。

---

## 3. Decision

### D1（单一真源）
消息面输入的唯一生产真源 = `lib/data/news_signal.py::get_news_signals(code)`。所有生产评分消费者（CLI / steps / strategies）必须经该函数 + `lib/scoring/scorer.py::score_news`，禁止自造常数分数或布尔信号。

### D2（缺失显式化）
`get_news_signals()` 的 `no_negative` 默认 `False`。仅在存在明确「已确认无负面」的数据来源时才允许为 `True`；当前无该数据源，故恒为 `False`。无信号时 `score_news()` 返回 `0.0` 并记 warning，语义为「数据缺失 / 中性」，与 `test_scorer_p0_1.py` 一致。

### D3（机器判据）
`scripts/gates/value_signal_check.py::V1` 用 AST 硬守卫扫描 `run.py`、`lib/strategy/steps.py`、`lib/data/news_signal.py`，禁止 `news_score = 常数` 与 `no_negative=True` 字面量；`--selftest` 自证注入能判红（P-10）。

### D4（pin 夹具边界）
`scripts/dual_run_diff.py:408` 与 `scripts/gates/scoring_baseline.py:66` 中的 `"no_negative": True` 是按 G2 注入的**固定测试输入**，用于保证双跑/评分基线确定性，不属于生产默认；按 G3 禁止为迎合判据改动注入值，因此保留原值，V1 扫描视野不含夹具脚本。

---

## 4. 影响与迁移

| 维度 | 影响 |
|---|---|
| 生产评分数值 | CLI 消息面 5.0 → 真实 `score_news`；主扫描 2.0 → 0.0（无真实信号时）；策略路径无真实信号时 2.0 → 0.0。均为**消除假值后的合法口径变化** |
| L3 双跑对拍 / L5 评分基线 | 全部外部取数已由 pin 注入固定值（G2），预期**逐字节不变**；若判红须先证明漂移来源，禁止改基线数字（G3） |
| L2 契约快照 / L7 路由归属 / L8–L10 | 不改端点与响应结构，预期逐字节不变 |
| 既有测试 | `test_scorer_p0_1.py` 断言不变；`test_baseline_pinning.py:80` 断言的是 pin 注入值，不变 |
| 新增判据 | `value_signal_check.py` V1 对生产路径判绿、对注入硬编码判红 |

**迁移步骤**：① 改 `news_signal.py` 默认 → ② 改 `steps.py` 与 `run.py` 调用唯一真源 → ③ 扩 V1 扫描范围 → ④ 串行跑 L0–L10 + doc_structure + `npm run test:e2e` + `value_signal_check.py --check/--selftest`，做前后字段级取证。

## 5. 回滚

按显式 pathspec 回滚本批 4 个文件即可（`run.py`、`lib/strategy/steps.py`、`lib/data/news_signal.py`、`scripts/gates/value_signal_check.py`）；回滚后 V1 重新判红 2 条，红灯重新暴露，不得通过修改 V1 或补白名单压红。
