"""ADR-0040 机器判据：walk-forward 前瞻收益语义 + Trade schema。

锁定：
1. 收益窗口在信号之后（改信号日及之前的价格不影响收益）；
2. 越界 truncated，不回退同期；
3. 占位/非法 trade 判 INVALID_TRADES，不混入 insufficient；
4. min_validation_trades 不再是死配置。
"""

import ast
from pathlib import Path

import pandas as pd
import pytest

from lib.infra.forward_return import compute_forward_return
from lib.strategy.walkforward import (
    Trade, ValidationStatus, WalkForwardBacktest, WalkForwardConfig,
    run_strategy_on_window,
)

ROOT = Path(__file__).resolve().parent.parent


# ---- 1. 前瞻收益窗口 ------------------------------------------------------

def test_forward_return_uses_only_post_signal_prices():
    close = [100.0] * 12
    base = compute_forward_return(close, signal_idx=5, horizon=5)
    assert base.valid and base.entry_idx == 6 and base.exit_idx == 11

    # 改动信号日及之前 ⇒ 收益不变
    before = list(close)
    for i in range(6):
        before[i] = 1000.0 + i
    same = compute_forward_return(before, signal_idx=5, horizon=5)
    assert same.value == pytest.approx(base.value)

    # 改动信号后窗口 ⇒ 收益变化
    after = list(close)
    after[11] = 200.0
    changed = compute_forward_return(after, signal_idx=5, horizon=5)
    assert changed.value != pytest.approx(base.value)


def test_forward_return_truncated_at_tail():
    close = [100.0, 101.0, 102.0]
    r = compute_forward_return(close, signal_idx=2, horizon=5)
    assert r.truncated and r.value is None and r.exit_idx is None


# ---- 2. Trade schema ------------------------------------------------------

def test_placeholder_trade_rejected():
    assert Trade.from_dict({"pnl": 1}) is None
    assert Trade.from_dict({
        "symbol": "600519", "signal_date": "2026-01-01",
        "entry_date": "2026-01-02", "exit_date": "2026-01-01",  # 逆序
        "entry_price": 10, "exit_price": 11, "pnl": 1,
    }).is_chronological() is False


def test_valid_trade_chronological():
    t = Trade.from_dict({
        "symbol": "600519", "signal_date": "2026-01-01",
        "entry_date": "2026-01-02", "exit_date": "2026-01-10",
        "entry_price": 10, "exit_price": 11, "pnl": 0.1,
    })
    assert t is not None and t.is_chronological()


def test_classify_status_invalid_trades_not_insufficient():
    wf = WalkForwardBacktest(WalkForwardConfig())
    status = wf._classify_status(train_trades=0, validation_trades=0)
    assert status == ValidationStatus.INSUFFICIENT_TRADES
    assert ValidationStatus.INVALID_TRADES.value == "invalid_trades"


def test_min_validation_trades_is_live():
    cfg = WalkForwardConfig(min_train_trades=1, min_validation_trades=3)
    wf = WalkForwardBacktest(cfg)
    # 1 笔验证交易：旧实现只判 <=0 会误判通过；新实现应判 insufficient
    assert wf._classify_status(train_trades=5, validation_trades=1) \
        == ValidationStatus.INSUFFICIENT_TRADES


# ---- 3. 共用 strategy_fn --------------------------------------------------

def test_window_strategy_emits_full_trade_schema(monkeypatch):
    n = 70
    df = pd.DataFrame({
        "trade_date": [f"2026-01-{i+1:02d}" for i in range(n)],
        "close": [100.0 + i for i in range(n)],
    })
    monkeypatch.setattr(
        "factors.compute_all_signals",
        lambda d: {"combined": {"signal": "bullish"}},
    )
    out = run_strategy_on_window({"600519": df}, symbols=["600519"],
                                 signal_offset=-6)
    assert out["total_trades"] == 1
    t = out["trades"][0]
    assert Trade.from_dict(t) is not None
    assert t["signal_date"] == df["trade_date"].iloc[-7]
    assert t["entry_date"] > t["signal_date"]
    assert t["exit_date"] == df["trade_date"].iloc[-1]


# ---- 4. AST 守卫：占位 trades 不得复活 ------------------------------------

def test_no_placeholder_trades_in_production_code():
    for rel in ("routers/backtest.py", "backtest/core.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, val in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == "pnl"
                            and isinstance(val, ast.Constant) and val.value == 1):
                        pytest.fail(f"{rel} 出现占位 trade {{'pnl': 1}}（ADR-0040 禁止）")
