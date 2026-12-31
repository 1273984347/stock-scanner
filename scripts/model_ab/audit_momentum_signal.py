#!/usr/bin/env python
"""V3 「5 日动量反向」信号构造复核（只读诊断，不改生产代码）。

复核 7 项：
1. V3 原样复现（文件名排序前 60 只 + 重叠窗口）
2. 全市场随机抽样 60 只（排除代码序选择偏差）
3. 非重叠采样（每 5 日 1 个样本，消除 5 日前瞻窗口自相关）
4. 分季度 IC 稳定性
5. 可交易性过滤（剔除停牌 / 涨跌停 / 信号日涨停）
6. 前复权仓 kline vs 不复权仓 kline_raw 对照
7. 动量五分位分组前瞻收益（判断是否极端值驱动）

用法：
    python scripts/model_ab/audit_momentum_signal.py --out cache/model-ab/momentum-audit.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats


def _resolve_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, *here.parents):
        if (cand / "AGENTS.md").is_file() and (cand / "lib").is_dir():
            return cand
    raise SystemExit("[audit_momentum] 无法定位仓库根")


ROOT = _resolve_root()
sys.path.insert(0, str(ROOT))
from lib.infra.forward_return import compute_forward_return  # noqa: E402


def _ic(factor: list[float], fwd: list[float]) -> dict:
    if len(fwd) < 10:
        return {"n": len(fwd), "rank_ic": None, "pvalue": None}
    r, p = stats.spearmanr(factor, fwd)
    return {
        "n": len(fwd),
        "rank_ic": round(float(r), 6),
        "pvalue": float(p),
    }


def _collect(store: str, codes: list[str] | None, step: int = 1,
             tradeable_only: bool = False, max_stocks: int | None = None) -> pd.DataFrame:
    """从本地仓收集 (code, date, factor, fwd5, quarter)。"""
    folder = ROOT / "data/store" / store
    files = sorted(folder.glob("*.parquet"))
    if codes is not None:
        wanted = set(codes)
        files = [f for f in files if f.stem in wanted]
    if max_stocks is not None:
        files = files[:max_stocks]
    rows = []
    for path in files:
        df = pd.read_parquet(path)
        if len(df) < 30 or "close" not in df.columns:
            continue
        close = df["close"].astype(float).to_numpy()
        dates = df["date"].astype(str).to_numpy()
        vol = df["volume"].astype(float).to_numpy() if "volume" in df.columns else np.ones(len(df))
        open_ = df["open"].astype(float).to_numpy() if "open" in df.columns else close
        code = path.stem
        limit = 0.198 if code.startswith(("300", "301", "688", "689")) else 0.098
        for i in range(10, len(close) - 6, step):
            fr = compute_forward_return(close, i, 5)
            if not fr.valid:
                continue
            factor = close[i] / close[i - 5] - 1.0
            if tradeable_only:
                if vol[i] <= 0 or vol[fr.entry_idx] <= 0:
                    continue
                if abs(open_[i] / close[i - 1] - 1.0) >= limit:
                    continue  # 信号日一字/涨跌停，次日难以按收盘价成交
                if abs(close[i] / close[i - 1] - 1.0) >= limit:
                    continue
            rows.append((code, dates[i][:7], factor, fr.value))
    return pd.DataFrame(rows, columns=["code", "date", "factor", "fwd5"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="cache/model-ab/momentum-audit.json")
    args = ap.parse_args()

    all_files = sorted((ROOT / "data/store/kline").glob("*.parquet"))
    codes = [p.stem for p in all_files]
    rng = np.random.default_rng(20261230)
    sample60 = sorted(rng.choice(codes, size=60, replace=False).tolist())

    # 1. V3 原样
    d1 = _collect("kline", None, step=1, max_stocks=60)
    # 2. 全市场随机 60 只
    d2 = _collect("kline", sample60, step=1)
    # 3. 全市场非重叠（每 5 日 1 样本）
    d3 = _collect("kline", None, step=5)
    # 4. 分季度（基于 d3）
    quarters = {str(q): _ic(g["factor"].tolist(), g["fwd5"].tolist())
                for q, g in d3.groupby("date") if len(g) >= 200}
    # 5. 可交易性过滤（全市场非重叠）
    d5 = _collect("kline", None, step=5, tradeable_only=True)
    # 6. 不复权仓对照（同样本集）
    d6 = _collect("kline_raw", sample60, step=1)
    # 7. 五分位分组（基于 d3）
    d3 = d3.copy()
    d3["bucket"] = pd.qcut(d3["factor"], 5, labels=["Q1最低", "Q2", "Q3", "Q4", "Q5最高"])
    buckets = {str(k): {"n": len(g), "mean_fwd5": round(float(g["fwd5"].mean()), 6),
                        "mean_factor": round(float(g["factor"].mean()), 6)}
               for k, g in d3.groupby("bucket", observed=False)}

    result = {
        "production_factor_definition": "factors.py:1576 momentum_5 = (close[-1]/close[-6]-1)*100; V3 同式",
        "production_weight_direction": "config/_types.py:61 momentum_5=0.10（正权重）; run.py:315 mom_5>0 加 2 分",
        "1_v3_original_sorted60_overlap": _ic(d1["factor"].tolist(), d1["fwd5"].tolist()),
        "2_random60_overlap": _ic(d2["factor"].tolist(), d2["fwd5"].tolist()),
        "3_full_market_nonoverlap": _ic(d3["factor"].tolist(), d3["fwd5"].tolist()),
        "4_quarterly_nonoverlap": quarters,
        "5_full_market_tradeable_nonoverlap": _ic(d5["factor"].tolist(), d5["fwd5"].tolist()),
        "6_raw_store_random60_overlap": _ic(d6["factor"].tolist(), d6["fwd5"].tolist()),
        "7_quintile_fwd5": buckets,
    }
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
