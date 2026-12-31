"""项目内数据仓同步命令（ADR-0033）。

用法：
    python scripts/data_sync.py --report
    python scripts/data_sync.py --verify                # manifest 账实对账（不取数）
    python scripts/data_sync.py --verify --fix-manifest # 对账并按盘上真值重建 manifest
    python scripts/data_sync.py --content               # 内容判据（P-122/123/124，不取数）
    python scripts/data_sync.py --datasets kline,index,snapshot,events --universe top50 --days 250
    python scripts/data_sync.py --datasets financial,fundflow --universe top20
    python scripts/data_sync.py --datasets kline --universe all --workers 4 --resume
    python scripts/data_sync.py --datasets kline_raw --universe all --workers 4 --resume

设计：
- 只做「取数 → 写本地仓」，不做分析与选股；
- 每只标的失败不影响其它标的，最后汇总成功/失败/跳过；
- 单标的请求间隔 `--sleep`（默认 0.05s），避免把公共网关打到限流；
- `--workers >1` 用线程池并发（2026-11-20 实测 4 并发/16 只零失败，全市场约 50min）；
- `--resume` 断点续跑：进度落 cache/data_sync_progress.json（gitignored），
  按当天日期隔离，中断后重跑跳过已成功标的——这是全市场能跑完的关键。
- kline（前复权，回测栈）与 kline_raw（不复权，默认栈/扫描）分仓同步（T7-g），
  两者口径绝不混写。
"""
import argparse
import json
import os
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PROGRESS = _ROOT / "cache" / "data_sync_progress.json"


def _universe(kind: str, limit: int):
    from lib.data.data_layer import get_realtime_quotes
    df = get_realtime_quotes()
    if df is None or df.empty:
        return []
    if "成交额" in df.columns:
        df = df.sort_values("成交额", ascending=False)
    codes = [str(c).zfill(6) for c in df["代码"].astype(str)]
    if kind == "all":
        return codes[:limit] if limit else codes
    if kind == "top50":
        return codes[:50]
    if kind == "top300":
        return codes[:300]
    if kind.startswith("codes="):
        return kind.split("=", 1)[1].split(",")
    return codes[:50]


# ---------------------------------------------------------------- 断点续跑
def _progress_path(dataset: str = "kline") -> pathlib.Path:
    """kline 沿用旧文件名（兼容已有进度）；其它数据集按名隔离。"""
    if dataset == "kline":
        return _PROGRESS
    return _PROGRESS.with_name(f"data_sync_progress_{dataset}.json")


def _load_progress(today: str, dataset: str = "kline") -> set:
    try:
        d = json.loads(_progress_path(dataset).read_text(encoding="utf-8"))
        if d.get("date") == today:
            return set(d.get("done", []))
    except (ValueError, OSError):
        pass
    return set()


def _save_progress(today: str, done: set, dataset: str = "kline") -> None:
    path = _progress_path(dataset)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"date": today, "done": sorted(done)}), encoding="utf-8")
    os.replace(tmp, path)


def sync_kline(codes, days, sleep, workers=1, resume=False, source="auto",
               dataset="kline"):
    """返回 (ok, fail, skipped)；resume 时跳过当天进度文件中已完成的标的。

    dataset="kline"（前复权，回测栈）或 "kline_raw"（不复权，默认栈/扫描）——
    复权口径由 prefer_adjusted 传给取数层，registry 按口径自动写对应仓（C15）。
    source="auto" 走多源栈且自动写本地仓；指定单源（如腾讯被 WAF 拦时用 westock）
    时取数层不写仓（use_local=False），这里显式补写回对应数据集。
    """
    from datetime import date
    from lib.data import local_store
    from lib.data.data_source_registry import get_stock_hist_multi_source, _store_key

    prefer_adjusted = (dataset == "kline")
    today = date.today().isoformat()
    done = _load_progress(today, dataset) if resume else set()
    todo = [c for c in codes if c not in done]
    skipped = len(codes) - len(todo)
    ok = fail = 0

    def pull(code):
        for _ in range(2):  # 单只最多重试 1 次
            try:
                df = get_stock_hist_multi_source(code, days=days,
                                                 prefer_adjusted=prefer_adjusted,
                                                 source=source)
                if not df.empty:
                    if source != "auto":
                        local_store.write_frame(dataset, _store_key(code), df)
                    return True
            except Exception:
                pass
            if sleep:
                time.sleep(sleep)
        return False

    def record(code, success):
        nonlocal ok, fail
        if success:
            ok += 1
            if resume:
                done.add(code)
        else:
            fail += 1

    if skipped:
        print(f"  {dataset} 断点续跑：跳过已完成 {skipped}，待处理 {len(todo)}",
              flush=True)

    if workers <= 1:
        for i, code in enumerate(todo, 1):
            record(code, pull(code))
            if resume and i % 50 == 0:
                _save_progress(today, done, dataset)
            if i % 20 == 0:
                print(f"  {dataset} {i}/{len(todo)} ok={ok} fail={fail}", flush=True)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(pull, c): c for c in todo}
            for i, fut in enumerate(as_completed(futs), 1):
                record(futs[fut], fut.result())
                if resume and i % 50 == 0:
                    _save_progress(today, done, dataset)
                if i % 20 == 0:
                    print(f"  {dataset} {i}/{len(todo)} ok={ok} fail={fail}",
                          flush=True)
    if resume:
        _save_progress(today, done, dataset)
    return ok, fail, skipped


def sync_index(codes, days, sleep):
    from lib.data.data_layer import get_index_hist
    ok = fail = 0
    for code in codes:
        df = get_index_hist(code, days=days)
        ok += 0 if df.empty else 1
        fail += 1 if df.empty else 0
        time.sleep(sleep)
    return ok, fail


def sync_snapshot(sleep):
    from lib.data.data_layer import get_realtime_quotes
    df = get_realtime_quotes(force=True)
    return (1, 0) if df is not None and not df.empty else (0, 1)


def prune_snapshots(root=None, keep: int = 30) -> int:
    """snapshot 保留期轮转（Δ7，2026-11-22）：按文件名日期升序保留最新 ``keep`` 份。

    snapshot 键 = YYYY-MM-DD（字典序 = 时间序），非日期命名的文件不动；
    有删除时重建 manifest（files 记账回到盘上真值，--verify 不漂移）。
    返回删除的文件数。
    """
    import re
    from lib.data import local_store

    r = pathlib.Path(root) if root is not None else local_store.STORE_ROOT
    d = r / "snapshot"
    if not d.is_dir():
        return 0
    files = sorted(p for p in d.glob("*.parquet")
                   if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.parquet", p.name))
    removed = 0
    if len(files) > keep:
        for p in files[:-keep]:
            try:
                p.unlink()
                removed += 1
            except OSError as e:
                print(f"  [warn] snapshot 清理失败 {p.name}: {e}", flush=True)
    if removed:
        local_store.rebuild_manifest()
        print(f"  snapshot 轮转：删除 {removed} 份，保留 {len(files) - removed} 份",
              flush=True)
    return removed


def sync_events(sleep):
    from config import get_config
    import lib.strategy.strategies as st
    ok = fail = 0
    for fn in (st.get_zt_candidates, st.get_lhb_candidates):
        df = fn(get_config())
        ok += 0 if df.empty else 1
        fail += 1 if df.empty else 0
    return ok, fail


# blocks 覆盖率判据（P-146）：部分板块失败时**整批不写**，避免"成功多少写多少"
# 把旧文件留在仓里、又让 manifest 显示"已最新"。
# 分母 = max(上一版文件数, 最新快照标的数)；两者都取不到时用下限兜底
# （全市场 A+B 股长期 >5,000，4,000 只用于拦截"只有几个板块成功"的灾难性情况）。
BLOCKS_COVERAGE_MIN_RATIO = 0.98
BLOCKS_EXPECTED_FLOOR = 4000


def _refresh_suffix(info: dict) -> str:
    """覆盖率行的刷新后缀：只在有批次记录的整批数据集上显示（P-146）。

    增量数据集（kline/financial 等）不写 fresh/stale，避免"只写了今天增量"被误读成"大部分过期"。
    """
    if info.get("fresh_files") is None:
        return ""
    rf = info.get("refresh") or {}
    state = "ok" if rf.get("ok") else "FAILED"
    cov = rf.get("coverage")
    cov_s = f"{cov:.1%}" if isinstance(cov, (int, float)) else "-"
    return (f" fresh={info['fresh_files']:5d} stale={info.get('stale_files') or 0:5d}"
            f" refresh={state}({cov_s})")


def _blocks_expected_count() -> tuple[int, str]:
    """blocks 本次刷新应覆盖的基数（P-146 覆盖率判据的分母）。"""
    from lib.data import local_store
    import pandas as pd

    blocks_dir = local_store.STORE_ROOT / "blocks"
    prev = sum(1 for _ in blocks_dir.glob("*.json")) if blocks_dir.exists() else 0
    snap_dir = local_store.STORE_ROOT / "snapshot"
    snaps = sorted(snap_dir.glob("*.parquet")) if snap_dir.exists() else []
    snap_n = 0
    if snaps:
        try:
            snap_n = len(pd.read_parquet(snaps[-1], columns=["代码"]))
        except Exception as exc:  # noqa: BLE001 - 快照读数失败不应阻断覆盖率判据
            print(f"  快照读数失败（分母退回文件数）: {exc}", flush=True)
    expected = max(prev, snap_n)
    if expected == 0:
        return BLOCKS_EXPECTED_FLOOR, "floor"
    return expected, f"prev={prev}/snapshot={snap_n}"


def sync_blocks(sleep):
    """新浪行业分类 → 全市场「个股→行业」映射落 blocks 仓（ADR-0033）。

    与其它数据集不同：板块映射只能整批拉取（84 个板块 → 成分股反建），无法逐只取，
    因此不走断点骨架。**写仓前必须过覆盖率判据**：部分板块失败导致映射明显偏少时整批不写，
    保持上次完整快照并返回非 0（P-146）。
    """
    from lib.data import local_store
    from lib.data.data_sector import fetch_industry_mapping

    t = time.time()
    res = fetch_industry_mapping(sleep=sleep)
    mapping = res.mapping
    expected, baseline = _blocks_expected_count()
    if not mapping:
        print(f"  blocks 拉取失败/为空，未写仓（失败板块 {len(res.failures)}/{res.sectors_total}）",
              flush=True)
        local_store.record_refresh("blocks", 0, expected, ok=False)
        return 0, 1, 0

    ratio = len(mapping) / expected
    if ratio < BLOCKS_COVERAGE_MIN_RATIO:
        print(f"  blocks 覆盖不足：{len(mapping)}/{expected}（{ratio:.1%} < "
              f"{BLOCKS_COVERAGE_MIN_RATIO:.0%}），整批不写；失败板块 "
              f"{len(res.failures)}/{res.sectors_total}", flush=True)
        for f in res.failures[:5]:
            print(f"    失败板块 {f['name']}({f['label']}): {f['reason']}", flush=True)
        print(f"  分母基线 {baseline}。若确认是标的池合法缩减，先用 "
              f"scripts/audit_blocks_gap.py 核对并删除退市文件后再重跑。", flush=True)
        local_store.record_refresh("blocks", len(mapping), expected, ok=False)
        return 0, 1, 0

    ok = 0
    for code, names in mapping.items():
        if local_store.write_json("blocks", code, names):
            ok += 1  # write_json 内部逐只 touch manifest
    local_store.record_refresh("blocks", ok, expected, ok=True)
    print(f"  blocks 落盘 {ok} 只 / {len(mapping)} 映射（覆盖 {ratio:.1%} / {expected}，"
          f"失败板块 {len(res.failures)}/{res.sectors_total}）{time.time()-t:.1f}s", flush=True)
    if res.failures:
        print(f"  ⚠️ 仍有 {len(res.failures)} 个板块失败，对应标的保留旧映射；"
              f"覆盖率达标故本次不阻断", flush=True)

    # 新股覆盖判据（P-147 防复发）：总量覆盖率看不见"哪只缺"，新股被 98% 阈值稀释。
    # 只告警不阻断——旧映射仍有效，阻断会让整仓停更；修复走 fill_missing_blocks.py。
    try:
        from lib.data.blocks_health import check_newstock_coverage
        cov = check_newstock_coverage()
        if cov["ok"]:
            print(f"  新股覆盖判据：无缺口（参检 {cov['checked']} 只）", flush=True)
        else:
            print(f"  ⚠️ 新股覆盖缺口：{cov['reason']}", flush=True)
            for item in cov["missing"][:10]:
                print(f"     缺 {item['code']}（上市 {item['list_date']}，"
                      f"{item['days_listed']} 天）", flush=True)
            if len(cov["missing"]) > 10:
                print(f"     ... 共 {len(cov['missing'])} 只", flush=True)
    except Exception as exc:  # noqa: BLE001 - 判据异常不得影响写仓结果
        print(f"  新股覆盖判据执行失败（不影响本次写仓）: {exc}", flush=True)
    return ok, 0, 0


# ---------------------------------------------------------------- 内容判据（P-122/123/124）

# schema 白名单单一真源 = lib.data.local_store.PARQUET_SCHEMA_WHITELIST
# （ADR-0036：判据与写仓契约共用一份，禁止两处漂移）。
# 升序判据覆盖的数据集（P-123）：date 必须单调不减
CONTENT_SORTED_DATASETS = ("kline", "kline_raw", "index")
# volume 交叉校验（P-122）：前复权不改成交量 ⇒ 同日 kline/kline_raw 比值应 ≈1，
# 超出带宽即单位错（×100 实测命中 610 只科创板）
VOLUME_RATIO_BAND = (0.2, 5.0)
# 复权口径交叉校验（Δ5/N4，2026-11-22）：比值恒定 = 两仓内容相同 = raw 仓被
# 前复权帧污染（或该股窗口内无除权事件——**个别恒定无法逐码判定**，只在
# 大面积恒定时判红：污染是源栈级的，中招是批量的）。
# 阈值标定（2026-11-22，ADR-0036 修复后 + Wind 对照的干净仓）：5507 对中
# 2007 只（36.5%）比值恒定 = 无除权合法态基线（000002/000006 三方实测
# 腾讯 raw==qfq==存 raw）；55% = 基线 + ~19pt 余量，可捕获 ≥千只级的
# 回落污染事件（腾讯曾在 250 日窗含除权的标的上必产生阶梯差值）。
ADJ_CHECK_MIN_COMMON = 100
ADJ_MASS_FAIL_RATIO = 0.55


def check_content(root=None, max_examples: int = 20) -> int:
    """--content：本地仓四项内容判据（只读盘，不取数）。

    1) 升序判据（P-123）：kline/kline_raw/index 每个文件 date 单调不减；
    2) schema 白名单（P-124）：parquet 列集必须 ∈ PARQUET_SCHEMA_WHITELIST；
    3) volume 交叉校验（P-122）：kline/kline_raw 同日 volume 比值 ∈ VOLUME_RATIO_BAND
       （前复权不改成交量，×100 单位错在此判红）；
    4) 复权口径交叉校验（Δ5）：kline/kline_raw 同日 close 比值全程恒定的标的
       超过阈值判红（比值恒定 ⇒ 两仓内容相同 = raw 被前复权帧污染的批量特征）。

    返回 0 = 全绿；1 = 任一判据有违例。
    """
    import pandas as pd
    from lib.data import local_store

    root = pathlib.Path(root) if root is not None else local_store.STORE_ROOT
    sort_viol = []    # (dataset, code, 顺序形态)
    schema_viol = []  # (dataset, code, 列集描述)
    frames = {}       # dataset -> {code: DataFrame(date 已 normalize, 升序)}

    for ds in CONTENT_SORTED_DATASETS:
        d = root / ds
        if not d.is_dir():
            print(f"  [warn] {ds}: 目录不存在，跳过")
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".parquet"):
                continue
            code = fn[:-len(".parquet")]
            try:
                df = pd.read_parquet(d / fn)
            except Exception as e:
                schema_viol.append((ds, code, f"不可读: {type(e).__name__}"))
                continue
            cols = tuple(map(str, df.columns))
            if cols not in local_store.PARQUET_SCHEMA_WHITELIST.get(ds, ()):
                schema_viol.append((ds, code, f"{len(cols)}列 {list(cols)[:6]}…"))
                continue
            if "date" not in df.columns:
                continue
            dates = pd.to_datetime(df["date"], errors="coerce").dt.normalize()
            diffs = dates.diff().dropna()
            if len(diffs) and (diffs < pd.Timedelta(0)).any():
                order = "desc" if (diffs <= pd.Timedelta(0)).all() else "mixed"
                sort_viol.append((ds, code, order))
            keep = [c for c in ("date", "volume", "close") if c in df.columns]
            frames.setdefault(ds, {})[code] = (
                df[keep].assign(date=dates)
                .dropna(subset=["date"]).sort_values("date"))

    ratio_viol = []  # (code, date, kline_volume, raw_volume, ratio)
    n_pairs = 0
    kl = frames.get("kline") or {}
    kr = frames.get("kline_raw") or {}
    lo, hi = VOLUME_RATIO_BAND
    for code in sorted(set(kl) & set(kr)):
        a, b = kl[code], kr[code]
        if a.empty or b.empty:
            continue
        common = set(a["date"]) & set(b["date"])
        if not common:
            continue
        d = max(common)
        va_s = a.loc[a["date"] == d, "volume"]
        vb_s = b.loc[b["date"] == d, "volume"]
        if va_s.empty or vb_s.empty:
            continue
        va, vb = float(va_s.iloc[-1]), float(vb_s.iloc[-1])
        if vb <= 0:
            continue
        n_pairs += 1
        r = va / vb
        if not (lo <= r <= hi):
            ratio_viol.append((code, str(d)[:10], va, vb, round(r, 3)))

    # 4) 复权口径交叉（Δ5/N4）：close 比值恒定的标的数 > max(5, 30%×比对数) 判红。
    adj_suspicious = []
    n_adj = 0
    for code in sorted(set(kl) & set(kr)):
        a, b = kl[code], kr[code]
        if a.empty or b.empty or "close" not in a.columns or "close" not in b.columns:
            continue
        m = a[["date", "close"]].merge(b[["date", "close"]], on="date",
                                       suffixes=("_k", "_r"))
        m = m[m["close_r"] > 0]
        if len(m) < ADJ_CHECK_MIN_COMMON:
            continue
        n_adj += 1
        ratio = m["close_k"] / m["close_r"]
        mean = float(ratio.mean())
        if mean <= 0:
            continue
        if float(ratio.std()) / mean < 1e-6:  # 比值全程恒定 ⇒ 两仓内容相同
            adj_suspicious.append(code)
    adj_fail = n_adj > 0 and len(adj_suspicious) > max(
        5, int(n_adj * ADJ_MASS_FAIL_RATIO))

    print("== 本地仓内容判据（--content）==")
    print(f"[{'FAIL' if sort_viol else 'PASS'}] 升序判据（P-123）: 违例 {len(sort_viol)}"
          + (f"  例: {sort_viol[:max_examples]}" if sort_viol else ""))
    print(f"[{'FAIL' if schema_viol else 'PASS'}] schema 白名单（P-124）: 违例 {len(schema_viol)}"
          + (f"  例: {schema_viol[:max_examples]}" if schema_viol else ""))
    print(f"[{'FAIL' if ratio_viol else 'PASS'}] volume 交叉（P-122）: 比对 {n_pairs} 对, "
          f"违例 {len(ratio_viol)}"
          + (f"  例: {ratio_viol[:max_examples]}" if ratio_viol else ""))
    print(f"[{'FAIL' if adj_fail else 'PASS'}] 复权口径交叉（Δ5）: 比对 {n_adj} 对, "
          f"比值恒定 {len(adj_suspicious)}"
          f"（阈值 >max(5, {int(ADJ_MASS_FAIL_RATIO * 100)}%) 判红；个别恒定属无除权合法态）"
          + (f"  例: {adj_suspicious[:max_examples]}" if adj_suspicious else ""))
    total = len(sort_viol) + len(schema_viol) + len(ratio_viol) + (1 if adj_fail else 0)
    if total == 0:
        print("[PASS] content: 四项判据全绿")
        return 0
    print(f"[FAIL] content: 共 {total} 条违例（P-122/123/124 存量修复路径见 ADR-0036；"
          f"Δ5 口径污染修复 = raw 栈 capability 过滤）")
    return 1


def _sync_json_dataset(dataset, codes, sleep, resume, fetch, success):
    """financial/fundflow 共用的断点同步骨架：取数层内部已写仓，这里只判成功+记进度。"""
    from datetime import date
    today = date.today().isoformat()
    done = _load_progress(today, dataset) if resume else set()
    todo = [c for c in codes if c not in done]
    skipped = len(codes) - len(todo)
    ok = fail = 0
    if skipped:
        print(f"  {dataset} 断点续跑：跳过已完成 {skipped}，待处理 {len(todo)}", flush=True)
    for i, code in enumerate(todo, 1):
        try:
            good = success(fetch(code))
        except Exception:
            good = False  # 单只失败不影响其它标的（fundflow 会抛 FundFlowUnavailableError）
        if good:
            ok += 1
            if resume:
                done.add(code)
        else:
            fail += 1
        time.sleep(sleep)
        if resume and i % 50 == 0:
            _save_progress(today, done, dataset)
        if i % 20 == 0:
            print(f"  {dataset} {i}/{len(todo)} ok={ok} fail={fail}", flush=True)
    if resume:
        _save_progress(today, done, dataset)
    return ok, fail, skipped


def sync_financial(codes, sleep, resume=False):
    from lib.scoring.data_tdx_fin_adapter import get_stock_fundamentals
    return _sync_json_dataset("financial", codes, sleep, resume,
                              get_stock_fundamentals, lambda r: r is not None)


def sync_fundflow(codes, sleep, resume=False, use_batch=True):
    """全市场资金流：批量层优先（ADR-0018 1 call → 逐码落仓），缺口逐股兜底。

    批量层命中的码直接写仓（与 seed 包同格式 {main_net_ratio, net_inflow_5d}），
    未命中的码（停牌/新股/批量失败）走逐股断点骨架。成功判据放宽为
    ``main_net_ratio is not None``——真实零值也算成功（原判据把合法零值
    误计为 fail，P-114 缺失语义下 None 才是缺失）。
    """
    from lib.data import local_store
    from lib.data.data_layer import get_stock_fund_flow

    batch_ok = 0
    todo = list(codes)
    if use_batch:
        try:
            from lib.data.data_layer import _get_market_fund_flow
            market = _get_market_fund_flow()
        except Exception as e:
            print(f"  fundflow 批量层不可用，整场走逐股: {type(e).__name__}", flush=True)
            market = {}
        if market:
            for code in codes:
                row = market.get(code)
                if row is None:
                    continue
                # ADR-0039：批量层是 1 日净额，落仓必须写 1d 键；
                # 旧写法把即时值塞进 net_inflow_5d，是本次推翻的语义错配。
                if local_store.write_json(
                        "fundflow", code,
                        {"main_net_ratio": row["main_net_ratio"],
                         "net_inflow_1d": row.get("net_inflow_1d"),
                         "net_inflow_5d": None,
                         "flow_window": 1,
                         "schema_version": 2}):
                    batch_ok += 1
            todo = [c for c in codes if c not in market]
            print(f"  fundflow 批量层落仓 {batch_ok}/{len(codes)}，"
                  f"缺口 {len(todo)} 只走逐股", flush=True)

    ok, fail, skipped = _sync_json_dataset(
        "fundflow", todo, sleep, resume, get_stock_fund_flow,
        lambda r: r is not None and r.get("main_net_ratio") is not None)
    return batch_ok + ok, fail, skipped


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", default="kline,index,snapshot,events",
                    help="逗号分隔：kline,kline_raw,index,snapshot,events,financial,fundflow,blocks")
    ap.add_argument("--universe", default="top50", help="top50/top300/all/codes=600519,000001")
    ap.add_argument("--limit", type=int, default=0, help="all 模式下的上限")
    ap.add_argument("--days", type=int, default=250)
    ap.add_argument("--sleep", type=float, default=0.05)
    ap.add_argument("--workers", type=int, default=1, help="kline/kline_raw 并发数（>1 走线程池）")
    ap.add_argument("--source", default="auto", help="kline 取数源：auto(默认多源栈) 或单源如 westock")
    ap.add_argument("--resume", action="store_true", help="断点续跑（进度落 cache/，按当天隔离）")
    ap.add_argument("--report", action="store_true", help="只打印本地仓覆盖，不取数")
    ap.add_argument("--verify", action="store_true",
                    help="manifest 账实对账（不取数）：manifest 记账 vs 盘上真值")
    ap.add_argument("--content", action="store_true",
                    help="内容判据（不取数）：date 升序 / schema 白名单 / volume 交叉校验"
                         "（P-122/123/124，修复路径见 ADR-0036）")
    ap.add_argument("--fix-manifest", action="store_true",
                    help="配合 --verify：按盘上真值重建 manifest（保留 updated_at/last_key）")
    ap.add_argument("--skip-non-trading", action="store_true",
                    help="非交易日直接退出 0（交易日历单源判定；调度链用，手动同步不加）")
    args = ap.parse_args()

    from lib.data import local_store

    if args.report:
        cov = local_store.coverage()
        if not cov:
            print("本地仓为空：data/store/")
            return 0
        for ds, info in cov.items():
            print(f"{ds:12s} files={info['files']:5d} rows={info['rows']:8d} "
                  f"updated={info['updated_at']}{_refresh_suffix(info)}")
        return 0

    if args.verify:
        truth = local_store.rebuild_manifest(dry_run=True)
        # 账侧必须读 manifest 原始 json（coverage().files 从盘上现算，漂移不可见）
        raw = json.loads(local_store.MANIFEST_PATH.read_text(encoding="utf-8"))
        acc_all = raw.get("datasets", {})
        drift = 0
        print(f"{'dataset':12s} {'账(files/rows)':>18s} {'实(files/rows)':>18s} 结论")
        for ds in sorted(set(acc_all) | set(truth)):
            acc = acc_all.get(ds) or {}
            real = truth.get(ds) or {}
            a = (acc.get("files", 0), acc.get("rows", 0))
            r = (real.get("files", 0), real.get("rows", 0))
            same = a == r
            drift += 0 if same else 1
            print(f"{ds:12s} {f'{a[0]}/{a[1]}':>18s} {f'{r[0]}/{r[1]}':>18s} "
                  f"{'OK' if same else 'DRIFT'}")
        if drift == 0:
            print("[PASS] manifest 账实一致")
            return 0
        print(f"[FAIL] {drift} 个数据集账实不符" +
              ("（--fix-manifest 重建）" if not args.fix_manifest else ""))
        if args.fix_manifest:
            local_store.rebuild_manifest()
            print("[OK] manifest 已按盘上真值重建")
            return 0
        return 1

    if args.content:
        return check_content(local_store.STORE_ROOT)

    # 会话单飞（Δ4，2026-11-22）：防双实例同跑互踩进度文件与 manifest。
    # 锁文件放 cache/（gitignored，不进备份与对账面）；进程退出自动释放 OS 锁。
    import atexit
    from lib.infra.file_lock import acquire_session_lock, release_session_lock

    _sync_lock_fd = acquire_session_lock(_ROOT / "cache" / "data_sync.lock")
    if _sync_lock_fd is None:
        print("[data_sync] 已有同步实例在跑（cache/data_sync.lock 被占用），退出")
        return 3
    atexit.register(release_session_lock, _sync_lock_fd)

    # 交易日门（Δ2，2026-11-22）：调度链加 --skip-non-trading——非交易日零网络
    # 零写仓（kline 首日刷新无新行，白跑 ~100min 流量）。手动同步不带本参数。
    if args.skip_non_trading:
        from datetime import date as _date
        from lib.data.trade_calendar import is_trading_day
        if not is_trading_day(_date.today()):
            print("[data_sync] 非交易日（交易日历），跳过同步")
            return 0

    sets = [s.strip() for s in args.datasets.split(",") if s.strip()]
    codes = _universe(args.universe, args.limit)
    print(f"目标数据集: {sets} | universe={args.universe} ({len(codes)} 只) | days={args.days} "
          f"| workers={args.workers} | source={args.source} | resume={args.resume}", flush=True)

    total_ok = total_fail = total_skip = 0
    for ds in sets:
        t = time.time()
        skip = 0
        if ds == "kline":
            ok, fail, skip = sync_kline(codes, args.days, args.sleep, args.workers,
                                        args.resume, args.source)
            total_skip += skip
        elif ds == "kline_raw":
            ok, fail, skip = sync_kline(codes, args.days, args.sleep, args.workers,
                                        args.resume, args.source, dataset="kline_raw")
            total_skip += skip
        elif ds == "index":
            ok, fail = sync_index(["000300", "000001", "399001"], args.days, args.sleep)
        elif ds == "snapshot":
            ok, fail = sync_snapshot(args.sleep)
            prune_snapshots()  # Δ7：保留 30 份，删除后重建 manifest 账
        elif ds == "events":
            ok, fail = sync_events(args.sleep)
        elif ds == "financial":
            ok, fail, skip = sync_financial(codes, args.sleep, args.resume)
            total_skip += skip
        elif ds == "fundflow":
            ok, fail, skip = sync_fundflow(codes, args.sleep, args.resume)
            total_skip += skip
        elif ds == "blocks":
            ok, fail, skip = sync_blocks(args.sleep)
        else:
            print(f"未知数据集: {ds}")
            continue
        total_ok += ok; total_fail += fail
        print(f"[{ds}] ok={ok} fail={fail} skip={skip} {time.time()-t:.1f}s", flush=True)

    print(f"\n合计 ok={total_ok} fail={total_fail} skip={total_skip}")
    print("本地仓覆盖：")
    for ds, info in local_store.coverage().items():
        print(f"  {ds:12s} files={info['files']:5d} rows={info['rows']:8d}{_refresh_suffix(info)}")
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
