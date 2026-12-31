# TODOS

> 任务唯一台账。每次操作后更新；完成项标 `[x]`，当日结束前归入「已完成」，
> 避免重复排期。最近更新：2026-11-27 02:55。

## 进行中

- [ ] blocks 反向缺口 23 只（新股，快照有但从未有映射）——新浪行业未收录，需评估兜底来源
- [ ] fundflow 359 只上游缺口待恢复后重跑

## 待办

- [ ] 公开仓 CI 首周观察：失败按根因修，不通过放宽判据或改基线压红
- [ ] 公开/内部文档边界复盘：评估 `docs/adr`、`docs/plans` 中可逐步公开的部分
- [ ] 复核继承 backlog（见下节），删除过时项后再排期

## 已完成（2026-11-29 · 第一性原理三条 P0）

- [x] **P0-3 推送交付完整性**（ADR-0038）：新增 `lib/infra/push_field_policy.py` 字段白名单（候选代码可发 /
      持仓类拒发）；`build_message_content` 恢复候选明细 + top10 + 4000 字符截断；`send_feishu_message`
      统一配置校验并写 `push_log`；删除 `run.py` 静默跳过分支，既有 `exit 1` 生效。
      判据 `tests/test_scan_notify_message_contract.py`（8 例，含 AST 守卫）。
- [x] **P0-2 资金流字段窗口契约**（ADR-0039，推翻 ADR-0018 D2）：新增 `net_inflow_1d` + `flow_window`；
      批量层不再把即时净额写入 `net_inflow_5d`；评分只认真 5d；JSON 仓 lazy 迁移；pin 增键不改 5d 值
      ⇒ L1/L3/L4/L5 逐字节不变。判据 `tests/features/test_fund_flow_window_contract.py`（8 例）。
- [x] **P0-1 walk-forward 语义契约**（ADR-0040）：新增 `lib/strategy/forward_return.py` 唯一前瞻收益实现；
      `Trade` schema + `INVALID_TRADES`；API/CLI 共用 `run_strategy_on_window`；`min_validation_trades` 生效；
      L4 加语义断言（占位 trades / invalid / schema 版本）并自证能判红；127 份旧结果归档 `cache/walkforward_legacy/`。
      判据 `tests/test_walkforward_p0_1_semantics.py`（8 例）+ `tests/test_backtest_baseline_semantics.py`（4 例）。
- [x] 三份 ADR：`docs/adr/0038-push-field-boundary.md` / `0039-...-supersede.md` / `0040-walkforward-semantics.md`；
      修复方案 `docs/plans/2026-11-29-p0-fix-plan.md`；审查报告 `docs/audit/first-principles-review-2026-11-29.md`。

## 已完成（2026-11-29）

- [x] **对抗性审查 P0-1 风控显示反转**：新增前端门控契约 `static/js/contracts/macro_gate.js`，
      `metrics.js` / `risk.js` / `apple_deck.js` / 预览页统一接入；`0` 保留为 0%，未知状态不再显示风控通过；
      AST 判据 `tests/test_macro_gate_display_contract.py` 锁定前后端枚举一致。
- [x] **对抗性审查 P0-2 端到端验证为空**：`tests/test_e2e.py` 去除 `skipif(True)` 并改为 6 条离线可跑用例；
      Playwright 断言同步当前 DOM，新增 `mockApi.ts` + `npm run test:e2e` + CI 独立 `e2e` job；实测 13/13 通过。
- [x] **侧栏选择器漂移连带修复**：`Sidebar.js` / `main.js` / `shortcuts.js` 由 `.nav-item` 统一为 `.sb-item`，
      补齐 `tests/test_sidebar_selector_contract.py`（e2e 首次接入时抓到面板点击失效）。
- [x] **P1/P2 收口**：AGENTS.md 的 CI/L1/ci_sim 事实同步；spark 标注「走势示意」、hero 日期改用数据时间戳；
      删除 `_loadWatch()` 重复全量扫描调用；踩坑集追加 P-148～P-150。
- [x] **前端设计稿入库（2026-11-29）**：`docs/preview/` 8 个设计稿 + README 索引共 9 文件提交；
      README 已去本地绝对路径与失效引用（`scripts/ui/build_e.mjs`）。

## 已完成（2026-11-27）

- [x] **manifest 一眼看新鲜度**：新增 `record_refresh`，blocks 批次结束写
      `fresh_files`/`stale_files`/`refresh{ok,coverage,attempted_at}`；失败尝试不改 `updated_at`；
      `--report` 输出 `fresh=5635 stale=0 refresh=ok(100.0%)`。
- [x] **blocks 覆盖率判据落地（P-146）**：`fetch_industry_mapping` 返回失败板块清单，
      `sync_blocks` 写前按 `max(上一版文件数, 快照标的数)` 校验，<98% 整批不写 + fail=1；
      `tests/test_blocks_coverage.py` 9 条判据；实跑 5,635/5,635、覆盖 100.0%。
- [x] **blocks 重跑补齐 750 只**：5,635/5,635 落盘、fail=0、113s；复核 stale=0（全仓 mtime 11-27）。
      与重跑前快照比对：5,290 一致 / 345 变化 / 0 新增 / 0 消失 / 0 空值；变化为清掉伪二级标签
      （"金属制品、机械和设备修理业" 194→1，造纸股误挂"黑色金属"等），一级行业计数稳定 ⇒ 质量改善。
      11-26 的缺口确认是**瞬时失败**，非源缺失；覆盖判据仍需补（P-146）。
- [x] **blocks 750 差额核对**（`scripts/audit_blocks_gap.py`，落 `cache/blocks_gap_2026-11-26.json`）：
      0 退市。742 只在当日快照（活标的）+ 8 只 B 股；过期集中在 12 个行业（专用设备 423 只）；
      反向缺口 23 只新股。根因＝12 个板块成分股拉取失败被 debug 吞掉 + 无覆盖判据（坑表 P-146）。
- [x] **清理 `scripts/` 下沉目录**：删除 49 个硬链接副本（同 inode，删名不删数据）+ 误建的
      `scripts/data/exports/`（清单为截断版，真实数据在 `data/exports/bulk/`）+ 一次性
      `restructure_project.ps1`。工作区零未跟踪，回到根级布局；未完成的迁移正式放弃。
- [x] **P0 工作区收尾（4 批提交）**：`af416e9` 忽略 backups；`2b0493b` 因子接入与证伪收口；
      `801d7d9` iFinD 取证脚本 7 个；`9b805b0` 批量取数工具 16 个 + `manifest.json` 入库。
- [x] iFinD 风险因子加权线**关闭**：严格前瞻两个零重叠窗口符号翻转（+39.95pp / −35.90pp，
      两窗平均 +2.03pp）⇒ 判定证伪，`use_ifind_risk_score` 保持 False 且不计划启用；
      ADR-0037 决策4 + 坑表 P-144 + AST 守卫（生产置 True 判红）。不做第三时点、不做反向、不做 regime。

## 已完成（2026-11-26）

- [x] north/south 强制重抓并重建 parquet（20:24；north 9,510 行 / south 275 行）

- [x] `financial` 5,580/5,580 成功；`fundflow` 5,222 只落仓（359 只上游不可用已登记）

- [x] `blocks` 刷新完成：19:23，4,885 只映射落盘（旧 5,635 文件保留待核）

- [x] 建立 `docs/data-freshness-gaps.md`：按类别列出新鲜度、缺口与刷新顺序

- [x] `.gitignore` 新增 `data/exports/` 忽略规则，避免 `git add -A` 误提交 5.9GB 导出数据
- [x] Go CLI 鉴权态真实命令回归：新增 opt-in 测试并本机实跑通过（30.5s）

- [x] 待推提交已全部推送（`8ad904a` → `423b4cb`），CI run `45799831564` 三平台全绿

- [x] 新增鉴权态回归：CI 用 fake CLI 验证解析路径；真实网络用
      `WESTOCK_GO_AUTH_TEST=1 pytest ... -q` opt-in 执行

- [x] SECURITY.md 新增漏洞报告模板（复制填写、脱敏要求）
- [x] Go CLI 未鉴权真实回归：隔离 HOME/APPDATA 实测 rc=1 + AUTH_REQUIRED，
      11 个封装全部降级为空且不抛错
- [x] Go CLI 未鉴权日志脱敏：AUTH_REQUIRED 一次性授权 URL（含 code=）不再写入日志

- [x] 推送 westock + 治理文件两批提交，公开仓 CI 三平台全绿（run `45673551198`）

- [x] 清理 `.env` 中 `FEISHU_*` 四行（飞书应用已删除，密钥失效）
- [x] 提交 westock 六类命令 WIP（`051eb31`，含契约测试）
- [x] 建立 `TODOS.md` / `HANDOVER.md` 实时台账
- [x] 删除 `TODO.md`：28 项未完成项已按主题归并进本文件，`AGENTS.md` / `CLAUDE.md` /
      `RULES.md` 的台账引用同步切到 `TODOS.md`
- [x] 补齐公开仓治理文件：`LICENSE` / `SECURITY.md` / `CHANGELOG.md` / `ROADMAP.md` /
      `CODE_OF_CONDUCT.md` / `CONTRIBUTING.md`
- [x] 公开仓 CI 三平台绿（重建后基线 run `45668417667`）
- [x] `trade_calendar` 冷却哨兵修复（`monotonic` 开机秒数下 `0.0` 误判）

## 继承自 TODO.md 的未完成项（2026-11-26 归档，待逐项复核）

> 原 `TODO.md` 已删除；以下按主题保留未完成项，复核后再排期，过时项直接删除。

### 运维 / 无人值守

- [ ] `pre-commit install --hook-type pre-push`（D-1 用户侧，10 分钟）
- [ ] `logs/paper_daily_*.log` 轮转与清理（并入 `bootstrap_schedules.ps1`）
- [ ] 实时快照日期校验（`data_realtime.py` 目前只验列不验日期）

### 架构遗留

- [ ] `config.py` 拆包二阶段（`config/` 包已存在，需确认剩余项是否仍有效）
- [ ] 代码审查 Batch B：L8 扫描扩围 + WS 每连接全量构造、`backup_create` 阻塞、双实例限流等

### 产品 backlog（P33–P38，长期未排期）

- [ ] 快捷键自定义、帮助中心、反馈入口、更新日志页
- [ ] PWA、响应式表格、触摸手势、移动导航、离线模式、移动端推送
- [ ] 共享观察列表、信号评论、策略分享、团队仪表盘、活动日志、权限角色
- [ ] 视觉回归测试、Lighthouse 性能监控、用户行为分析
- [ ] paper trading 累计 60+ 天；5 批 commit 策略模板

## 归档规则

- 完成项保留 7 天后删除，只保留结论与日期；详细过程进 `CHANGELOG.md` 或提交信息。
