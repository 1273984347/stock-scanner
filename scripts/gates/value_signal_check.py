#!/usr/bin/env python
"""价值型判据（L11 候选）：回答「算得对不对、有没有真实证据」，而非「变没变」。

与 L0–L10 守恒判据的分工：
- L2–L10 只校验当前 vs 基线逐字段一致，无法发现「三路径硬编码假消息面」等价值型缺陷。
- 本判据检查三条价值型红线：
  V1 消息面跨路径语义一致性（禁止常数 news_score / no_negative=True 冒充真实数据）
  V2 前瞻收益唯一口径与非同期（ADR-0040 + 独占 trades 契约）
  V3 本地仓真实前瞻收益与信号有效性证据（禁 mock 冒充，输出可复算读数）

纪律：本判据不豁免、不补白名单、不放宽既有门禁；红灯必须按根因修。

用法：
    python scripts/gates/value_signal_check.py --check
    python scripts/gates/value_signal_check.py --selftest
    python scripts/gates/value_signal_check.py --check --out cache/model-ab/value-signals.json
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd


def _resolve_root(start: Path) -> Path:
    for cand in (start, *start.parents):
        if (cand / "AGENTS.md").is_file() and (cand / "lib").is_dir():
            return cand
    raise SystemExit("[value_signal_check] 无法定位仓库根")


ROOT = _resolve_root(Path(__file__).resolve().parent)
KLINE_DIR = ROOT / "data/store/kline"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def v1_news_semantics(root: Path = ROOT) -> dict:
    """V1：生产路径禁止用常数或固定布尔值冒充消息面评分。"""
    red: list[str] = []
    findings: list[str] = []

    run_py = root / "run.py"
    if run_py.is_file():
        tree = _parse(run_py)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "news_score" and isinstance(node.value, ast.Constant):
                        if isinstance(node.value.value, (int, float)):
                            red.append(f"V1 HARDCODED_NEWS_SCORE: run.py:{node.lineno} news_score={node.value.value}")

    for rel in ("lib/strategy/steps.py", "lib/data/news_signal.py"):
        p = root / rel
        if not p.is_file():
            continue
        tree = _parse(p)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if (isinstance(k, ast.Constant) and k.value == "no_negative"
                            and isinstance(v, ast.Constant) and v.value is True):
                        red.append(f"V1 HARDCODED_NO_NEGATIVE: {rel}:{node.lineno} no_negative=True")

    strategies_py = root / "lib/strategy/strategies.py"
    if strategies_py.is_file():
        src = strategies_py.read_text(encoding="utf-8")
        findings.append("strategies.py uses get_news_signals" if "get_news_signals(code)" in src
                        else "strategies.py news source unknown")

    return {"pass": not red, "red": red, "findings": findings}


def v2_forward_return_semantics(root: Path = ROOT) -> dict:
    """V2：ADR-0040 唯一前瞻口径 + 无占位 trades 委托。"""
    red: list[str] = []
    sys.path.insert(0, str(root))
    try:
        from lib.infra.forward_return import compute_forward_return
        close = [100.0 + i for i in range(20)]
        r = compute_forward_return(close, 4, 5)
        if r.entry_idx != 5 or r.exit_idx != 10 or not r.valid:
            red.append(f"V2 FORWARD_WINDOW: entry={r.entry_idx} exit={r.exit_idx} valid={r.valid}")
        if abs(r.value - (close[10] / close[5] - 1.0)) > 1e-12:
            red.append("V2 FORWARD_VALUE: 非 T+1 买入持有 5 日收益")
        tail = compute_forward_return([1.0, 2.0, 3.0], 2, 5)
        if tail.valid or tail.value is not None or not tail.truncated:
            red.append("V2 TAIL_TRUNCATION: 尾部不足应 truncated 且 value=None，禁止回退同期")
    except Exception as exc:
        red.append(f"V2 IMPORT_OR_RUN_FAILED: {exc}")

    for rel in ("routers/backtest.py", "backtest/core.py"):
        p = root / rel
        if not p.is_file():
            red.append(f"V2 MISSING_FILE: {rel}")
            continue
        tree = _parse(p)
        has_delegate = False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "strategy_fn":
                seg = ast.get_source_segment(p.read_text(encoding="utf-8"), node) or ""
                if "run_strategy_on_window" in seg:
                    has_delegate = True
        if not has_delegate:
            red.append(f"V2 NO_DELEGATE: {rel}::strategy_fn 未委托 run_strategy_on_window")
        if '"pnl": 1' in p.read_text(encoding="utf-8"):
            red.append(f"V2 PLACEHOLDER_TRADES: {rel} 含占位 trades")

    return {"pass": not red, "red": red}


def v3_real_evidence(root: Path = ROOT, max_stocks: int = 60, min_samples: int = 200) -> dict:
    """V3：用本地仓真实 K 线计算前瞻收益与动量 IC，证明证据链非 mock。"""
    red: list[str] = []
    kline_dir = root / "data/store/kline"
    if not kline_dir.is_dir():
        return {"pass": False, "red": ["V3 NO_LOCAL_STORE: data/store/kline 不存在"], "evidence": {}}
    sys.path.insert(0, str(root))
    try:
        from lib.infra.forward_return import compute_forward_return
        from lib.scoring.alpha import AlphaSynthesizer
    except Exception as exc:
        return {"pass": False, "red": [f"V3 IMPORT_FAILED: {exc}"], "evidence": {}}

    factors, fwd5, bad_window = [], [], 0
    files = sorted(kline_dir.glob("*.parquet"))[:max_stocks]
    for path in files:
        df = pd.read_parquet(path)
        if len(df) < 30 or "close" not in df.columns:
            continue
        close = df["close"].astype(float).to_numpy()
        for i in range(10, len(close) - 6):
            fr = compute_forward_return(close, i, 5)
            if not fr.valid:
                continue
            if fr.entry_idx != i + 1 or fr.exit_idx != i + 6:
                bad_window += 1
            factors.append(close[i] / close[i - 5] - 1.0)
            fwd5.append(fr.value)

    n = len(fwd5)
    arr = np.asarray(fwd5, dtype=float)
    nonzero_ratio = float(np.mean(arr != 0)) if n else 0.0
    ic = AlphaSynthesizer.compute_ic(pd.Series(factors), pd.Series(fwd5)) if n else {}

    if n < min_samples:
        red.append(f"V3 INSUFFICIENT_SAMPLES: {n} < {min_samples}")
    if nonzero_ratio < 0.5:
        red.append(f"V3 DEGENERATE_FORWARD: nonzero_ratio={nonzero_ratio:.3f} < 0.5")
    if bad_window:
        red.append(f"V3 NON_FORWARD_WINDOW: {bad_window} 样本非 signal_idx+1 起")
    rank_ic = ic.get("rank_ic")
    if rank_ic is None or not math.isfinite(float(rank_ic)):
        red.append("V3 INVALID_IC: rank_ic 非有限数")

    evidence = {
        "evidence_source": "data/store/kline",
        "stocks_scanned": len(files),
        "n_samples": n,
        "nonzero_fwd_ratio": round(nonzero_ratio, 4),
        "rank_ic_5d_momentum": round(float(rank_ic), 6) if rank_ic is not None and math.isfinite(float(rank_ic)) else None,
        "ic_pvalue": ic.get("rank_ic_pvalue"),
        "forward_window": "entry=signal_idx+1, exit=signal_idx+6 (T+1, hold 5d)",
        "note": "IC 正负为策略有效性结论；本判据仅要求证据真实、非退化、可复算，不要求 IC 为正",
    }
    return {"pass": not red, "red": red, "evidence": evidence}


def run_check(root: Path = ROOT, max_stocks: int = 60, min_samples: int = 200) -> dict:
    v1, v2, v3 = (v1_news_semantics(root), v2_forward_return_semantics(root),
                  v3_real_evidence(root, max_stocks, min_samples))
    red = v1["red"] + v2["red"] + v3["red"]
    return {
        "status": "PASS" if not red else "FAIL",
        "red": red,
        "checks": {"V1": v1, "V2": v2, "V3": v3},
    }


def selftest() -> int:
    """P-10：判据必须自证能判红（注入四类故障）。"""
    import tempfile
    sys.path.insert(0, str(ROOT))
    failures = []

    # 注入 1：硬编码 news_score + 假确认 no_negative
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        (r / "run.py").write_text("news_score = 5.0\n", encoding="utf-8")
        if v1_news_semantics(r)["pass"]:
            failures.append("注入硬编码 news_score 未判红")
        (r / "lib/data").mkdir(parents=True)
        (r / "lib/data/news_signal.py").write_text(
            "def get_news_signals(code):\n    return {'no_negative': True}\n", encoding="utf-8"
        )
        if v1_news_semantics(r)["pass"]:
            failures.append("注入假确认 no_negative=True 未判红")
        (r / "run.py").write_text("news_score = score_news(**get_news_signals(code))\n", encoding="utf-8")
        (r / "lib/data/news_signal.py").write_text(
            "def get_news_signals(code):\n    return {'no_negative': False}\n", encoding="utf-8"
        )
        if not v1_news_semantics(r)["pass"]:
            failures.append("无硬编码时 V1 误判红")

    # 注入 2：同期回看收益（无 run_strategy_on_window 委托）必须判红
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        (r / "routers").mkdir(parents=True)
        (r / "routers/backtest.py").write_text(
            "def strategy_fn(df):\n"
            "    return {'pnl': df['close'].iloc[-1] / df['close'].iloc[-6] - 1}\n",
            encoding="utf-8",
        )
        v2 = v2_forward_return_semantics(r)
        if v2["pass"] or not any("NO_DELEGATE" in x for x in v2["red"]):
            failures.append("注入同期回看收益实现未判红")
    try:
        from lib.infra.forward_return import compute_forward_return
        if compute_forward_return([100.0 + i for i in range(20)], 10, 5).entry_idx <= 10:
            failures.append("唯一前瞻口径未保证 entry > signal_idx")
    except Exception as exc:
        failures.append(f"前瞻口径自证失败: {exc}")

    # 注入 3：占位 trades
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        (r / "routers").mkdir(parents=True)
        (r / "routers/backtest.py").write_text(
            "def strategy_fn():\n    return {'trades': [{'pnl': 1}]}\n", encoding="utf-8"
        )
        if v2_forward_return_semantics(r)["pass"]:
            failures.append("注入占位 trades 未判红")

    # 注入 4：无本地仓证据
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        if v3_real_evidence(r)["pass"]:
            failures.append("注入空本地仓未判红")

    if failures:
        print("[SELFTEST FAIL] " + "; ".join(failures))
        return 1
    print("[SELFTEST PASS] 4 类故障注入均判红；无硬编码时 V1 判绿")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-stocks", type=int, default=60)
    ap.add_argument("--min-samples", type=int, default=200)
    args = ap.parse_args()
    if args.selftest:
        raise SystemExit(selftest())
    if not args.check:
        ap.print_help()
        return

    result = run_check(max_stocks=args.max_stocks, min_samples=args.min_samples)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(f"[value_signal_check] {result['status']} -> {out}")
    else:
        print(text)
    if result["red"]:
        print(f"[value_signal_check] {len(result['red'])} 条红灯，禁止放宽判据或补白名单压红：")
        for item in result["red"]:
            print("  - " + item)
    raise SystemExit(0 if result["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
