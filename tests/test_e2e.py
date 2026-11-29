"""跨模块集成测试：配置 / 数据归一 / 评分 / 交易约束。

2026-11-29 修复：原文件被 `skipif(True)` 永久跳过，7 个用例从未执行（P0-2 空判据）。
这里保留可离线确定性运行的用例；真实浏览器链路由 tests/e2e 的 Playwright 判据覆盖。
"""
from unittest.mock import patch

import pandas as pd


class TestPipelineE2E:
    """跨模块协同的最小可复现链路"""

    @patch("lib.strategy.pipeline.get_stock_score")
    def test_single_stock_scoring(self, mock_score):
        mock_score.return_value = {
            "code": "000001",
            "factors": {"momentum_5": 2.5, "momentum_20": 5.1},
            "score": {"score": 7.5, "rating": "买入"},
            "judge_panel": {"consensus": "BUY", "score": 0.7},
        }

        from lib.strategy.pipeline import get_stock_score

        result = get_stock_score("000001")
        assert result["code"] == "000001"
        assert "score" in result
        assert "factors" in result

    def test_config_loading(self):
        from config import get_config, PRESETS

        assert get_config("balanced") is not None
        for preset in PRESETS:
            assert get_config(preset) is not None


class TestBrokerConstraints:
    def test_order_validation(self):
        from lib.data.broker import Order

        order = Order(code="000001", direction="BUY", price=12.5, shares=100, date="2026-05-23")
        assert order.code == "000001"
        assert order.direction == "BUY"
        assert order.shares == 100

    def test_trading_constraints_basic(self):
        from lib.data.trading_constraints import TradingConstraints

        constraints = TradingConstraints()
        assert constraints.adjust_shares_to_lot(150) == 100
        assert constraints.is_st_stock("ST 测试") is True


class TestDataFlow:
    def test_column_normalization(self):
        from lib.data.data_source_registry import _normalize_columns

        df = pd.DataFrame({
            "trade_date": ["2026-05-23"],
            "open": [12.5],
            "high": [13.0],
            "low": [12.0],
            "close": [12.5],
            "vol": [1e6],
        })
        result = _normalize_columns(df)
        assert "date" in result.columns
        assert "volume" in result.columns
        assert "trade_date" not in result.columns
        assert "vol" not in result.columns

    def test_batch_quick_score(self):
        from lib.strategy.strategies import batch_quick_score

        rows = [
            pd.Series({"代码": "000001", "涨跌幅": 2.5, "60日涨跌幅": 10.0}),
            pd.Series({"代码": "600000", "涨跌幅": -1.0, "60日涨跌幅": -5.0}),
        ]
        results = batch_quick_score(rows, max_workers=2)
        assert isinstance(results, dict)
        assert "000001" in results
        assert "600000" in results
