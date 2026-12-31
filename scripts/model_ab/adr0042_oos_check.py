#!/usr/bin/env python
"""ADR-0042 样本外检验：momentum_5 正权重是否有时间外证据支持。

预声明门槛（禁止事后调参）：
  G1 OOS 周频横截面 RankIC 均值 < 0
  G2 |ICIR| >= 0.15 或 t <= -2.0
  G3 OOS 低动量组(Q1) - 高动量组(Q5) 扣双边成本 0.002 后均值 > 0
  G4 OOS 至少 3/4 个季度 IC < 0
四项全满足 => 支持「翻转/降权进入 ADR 决策」；否则 => 证据不足，维持正权重并登记风险。

口径纪律：
- 严格时间切分：IS 信号日及前瞻窗口均 <= 2025-12-31；OOS 信号日 >= 2026-01-01。
- 每只股票每 5 交易日仅取 1 个非重叠样本，消除窗口重叠自相关。
- 周频横截面 IC（选股为横截面排序），而非混合池 IC。
- 前瞻收益唯一真源 = lib.infra.forward_return.compute_forward_return（ADR-0040）。

用法：
    python scripts/model_ab/adr0042_oos_check.py --out cache/model-ab/adr0042-oos.json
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
    raise SystemExit("[adr0042] 无法定位仓库根")


ROOT = _resolve_root()
sys.path.insert(0, str(ROOT))
from lib.infra.forward_return import compute_forward_return  # noqa: E402

IS_END = "2025-12-31"
OOS_START = "2026-01-01"
COST_BPS = 0.002  # 双边 0.2%（佣金+印花税+滑点保守估计）


def _collect() -> pd.DataFrame:
    folder = ROOT / "data/store/kline"
    rows = []
    for path in sorted(folder.glob("*.parquet")):
        df = pd.read_parquet(path)
        if len(df) < 30 or "close" not in df.columns or "date" not in df.columns:
            continue
        close = df["close"].astype(float).to_numpy()
        dates = pd.to_datetime(df["date"]).astype(str).to_numpy()
        code = path.stem
        for i in range(20, len(close) - 6, 5):
            fr = compute_forward_return(close, i, 5)
            if not fr.valid or fr.entry_idx != i + 1 or fr.exit_idx != i + 6:
                continue
            sig_date, exit_date = dates[i], dates[fr.exit_idx]
            rows.append((
                code, sig_date, exit_date,
                close[i] / close[i - 5] - 1.0,
                close[i] / close[i - 10] - 1.0,
                close[i] / close[i - 20] - 1.0,
                fr.value,
            ))
    return pd.DataFrame(rows, columns=[
        "code", "signal_date", "exit_date", "mom5", "mom10", "mom20", "fwd5"
    ])


def _weekly_ic(week: pd.DataFrame, factor_col: str) -> tuple[float, float, float, int]:
    """按周计算横截面 RankIC 与 Q1-Q5 多空收益。"""
    sub = week[["code", factor_col, "fwd5"]].dropna()
    if len(sub) < 30:
        return (np.nan, np.nan, np.nan, len(sub))
    ic, _ = stats.spearmanr(sub[factor_col], sub["fwd5"])
    try:
        q = pd.qcut(sub[factor_col], 5, labels=False, duplicates="drop")
        low = sub.loc[q == 0, "fwd5"].mean()
        high = sub.loc[q == q.max(), "fwd5"].mean()
        spread = float(low - high)
    except ValueError:
        spread = np.nan
    return (float(ic), spread, float(low), len(sub))


def _ic_stats(ics: list[float]) -> dict:
    arr = np.asarray([x for x in ics if np.isfinite(x)], dtype=float)
    if len(arr) < 5:
        return {"n_weeks": len(arr), "mean_ic": None, "icir": None, "t_stat": None, "neg_ratio": None}
    sd = float(arr.std(ddof=1))
    return {
        "n_weeks": len(arr),
        "mean_ic": round(float(arr.mean()), 6),
        "ic_std": round(sd, 6),
        "icir": round(float(arr.mean() / sd), 4) if sd else None,
        "t_stat": round(float(arr.mean() / (sd / np.sqrt(len(arr)))), 4) if sd else None,
        "neg_ratio": round(float(np.mean(arr < 0)), 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="cache/model-ab/adr0042-oos.json")
    args = ap.parse_args()

    df = _collect()
    # 严格无泄漏：IS 的前瞻窗口也必须落在 IS 内
    is_df = df[(df["signal_date"] <= IS_END) & (df["exit_date"] <= IS_END)].copy()
    oos_df = df[df["signal_date"] >= OOS_START].copy()
    for d in (is_df, oos_df):
        d["week"] = pd.to_datetime(d["signal_date"]).dt.to_period("W").astype(str)
        d["quarter"] = pd.to_datetime(d["signal_date"]).dt.to_period("Q").astype(str)

    def _weekly_frame(d: pd.DataFrame, factor_col: str = "mom5") -> pd.DataFrame:
        recs = []
        for wk, g in d.groupby("week"):
            ic, spread, low, n = _weekly_ic(g, factor_col)
            if np.isfinite(ic):
                recs.append((wk, g["quarter"].iloc[0], ic, spread, low, n))
        return pd.DataFrame(recs, columns=["week", "quarter", "ic", "spread", "low", "n"])

    is_w = _weekly_frame(is_df)
    oos_w = _weekly_frame(oos_df)
    oos_w10 = _weekly_frame(oos_df, "mom10")
    oos_w20 = _weekly_frame(oos_df, "mom20")

    # 体制分层：沪深300 周收益
    regime = {}
    idx_files = sorted((ROOT / "data/store/index").glob("*000300*"))
    if idx_files:
        idx = pd.read_parquet(idx_files[0])
        idx["date"] = pd.to_datetime(idx["date"])
        idx = idx.sort_values("date")
        idx["week"] = idx["date"].dt.to_period("W").astype(str)
        wk_close = idx.groupby("week")["close"].last()
        wk_ret = wk_close.pct_change()
        merged = oos_w.set_index("week").join(wk_ret.rename("idx_ret"), how="inner")
        up = merged.loc[merged["idx_ret"] > 0, "ic"].tolist()
        down = merged.loc[merged["idx_ret"] <= 0, "ic"].tolist()
        regime = {
            "source": str(idx_files[0].relative_to(ROOT)).replace("\\", "/"),
            "up_weeks": _ic_stats(up),
            "down_weeks": _ic_stats(down),
        }

    spread = oos_w["spread"].dropna()
    spread_net = spread - COST_BPS
    quarters = {
        str(q): {"n_weeks": len(g), "mean_ic": round(float(g["ic"].mean()), 6),
                 "mean_spread_net": round(float(g["spread"].mean() - COST_BPS), 6)}
        for q, g in oos_w.groupby("quarter")
    }

    g1 = (_ic_stats(oos_w["ic"].tolist())["mean_ic"] or 0) < 0
    st = _ic_stats(oos_w["ic"].tolist())
    g2 = (st["icir"] is not None and abs(st["icir"]) >= 0.15) or (st["t_stat"] is not None and st["t_stat"] <= -2.0)
    g3 = len(spread_net) > 0 and float(spread_net.mean()) > 0
    g4 = sum(1 for v in quarters.values() if v["mean_ic"] < 0) >= max(3, int(np.ceil(len(quarters) * 0.75)))

    result = {
        "split": {"is": f"signal_date<={IS_END} and exit_date<={IS_END}", "oos": f"signal_date>={OOS_START}"},
        "sampling": "每只股票每 5 交易日 1 个非重叠样本；周频横截面 RankIC",
        "cost_bps_double_side": COST_BPS,
        "is_mom5_weekly": _ic_stats(is_w["ic"].tolist()),
        "oos_mom5_weekly": st,
        "oos_mom10_weekly": _ic_stats(oos_w10["ic"].tolist()),
        "oos_mom20_weekly": _ic_stats(oos_w20["ic"].tolist()),
        "oos_quarterly": quarters,
        "oos_spread_q1_minus_q5": {
            "n_weeks": len(spread),
            "mean_gross": round(float(spread.mean()), 6) if len(spread) else None,
            "mean_net_after_cost": round(float(spread_net.mean()), 6) if len(spread) else None,
            "win_rate_net": round(float((spread_net > 0).mean()), 4) if len(spread) else None,
        },
        "regime_by_hs300": regime,
        "pre_declared_gates": {"G1_oos_ic_negative": g1, "G2_icir_or_t": g2,
                               "G3_spread_net_positive": g3, "G4_quarter_consistency": g4},
        "verdict": ("支持翻转或降权进入 ADR 决策" if all((g1, g2, g3, g4))
                    else "证据不足，维持正权重并登记风险"),
        "n_samples": {"is": len(is_df), "oos": len(oos_df)},
    }
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
