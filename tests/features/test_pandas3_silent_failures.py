"""pandas 3 静默失效修复的行为判据（PR #16）。

两处已确认静默失效：
1. routers/backtest.py `_compute_walkforward`：原判定 `hist.index.dtype == object`
   在 pandas 3 字符串推断（str dtype）下恒 False，无 date 列时日期集合静默为空。
   修复并入 `pd.api.types.is_string_dtype`。该函数体因此偏离 L9 迁移冻结快照，
   已登记 MIGRATION_DIVERGENCES["walkforward"]，行为正确性由本文件覆盖。
2. lib/data/data_protocol.py `normalize_kline`：契约声明 date 为 datetime64[ns]，
   但 to_datetime 不强制精度，pandas 3 推断非 ns。修复 astype("datetime64[ns]")。
"""

import pandas as pd

from lib.data.data_protocol import normalize_kline


def test_normalize_kline_forces_datetime64_ns():
    df = pd.DataFrame({
        "date": ["2026-01-01", "2026-01-02"],
        "open": [10.0, 10.1], "high": [10.5, 10.6],
        "low": [9.5, 9.6], "close": [10.2, 10.3],
        "volume": [1000, 1100],
    })
    out = normalize_kline(df)
    assert str(out["date"].dtype) == "datetime64[ns]"


def test_walkforward_collects_dates_from_string_index(monkeypatch):
    """无 date 列、索引为字符串 dtype（非 object）时，日期集合不得静默为空。

    pandas 2 下用 StringDtype 复现同一判定形态：index.dtype != object 且
    is_string_dtype 为 True；pandas 3 的 str 推断同理。
    """
    import routers.backtest as bt
    import lib.strategy.walkforward as wf_mod

    dates = ["2026-01-01", "2026-01-02", "2026-01-03"]
    hist = pd.DataFrame(
        {"close": [10.0, 10.1, 10.2]},
        index=pd.Index(dates, dtype="string[python]"),
    )
    assert hist.index.dtype != object
    assert pd.api.types.is_string_dtype(hist.index)
    assert "date" not in hist.columns

    captured = {}

    class _FakeWalkForward:
        def __init__(self, config):
            self.config = config

        def run(self, strategy_fn, market_data, dates, symbols, strategy_name):
            captured["dates"] = list(dates)
            captured["symbols"] = list(symbols)
            return []

    monkeypatch.setattr(bt, "_validate_stock_code", lambda s: s)
    monkeypatch.setattr(bt, "_get_orchestrator", lambda *a, **k: object())
    monkeypatch.setattr(
        bt, "_batch_get_stock_hist",
        lambda codes, days=120, source="auto": {"000001": hist},
    )
    monkeypatch.setattr(wf_mod, "WalkForwardBacktest", _FakeWalkForward)

    result = bt._compute_walkforward("000001", 120, 30, 30)

    assert captured["dates"] == dates
    assert result["config"]["symbols"] == ["000001"]
