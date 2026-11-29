"""ADR-0039 机器判据：资金流字段窗口契约。

锁定三件事：
1. 同花顺即时批量层只产 1d，不得写 net_inflow_5d；
2. 评分层 5 日阈值只认真 5d，1d 值不加分；
3. v1 旧记录 lazy 迁移：1d=旧值、5d=None、保留 legacy_raw。
"""

import ast
from pathlib import Path

import pandas as pd
import pytest

from lib.data.data_protocol import (
    FLOW_WINDOW_1D, FLOW_WINDOW_5D, FUND_FLOW_SCHEMA_VERSION,
    make_fund_flow_1d, make_fund_flow_5d, normalize_fund_flow,
)
from lib.scoring.scorer import score_capital_flow

ROOT = Path(__file__).resolve().parent.parent.parent


# ---- 1. 生产端：1d 不得冒充 5d ------------------------------------------

def test_market_batch_emits_1d_not_5d():
    from lib.data import data_layer
    df = pd.DataFrame({
        "股票代码": ["600519", "000001"],
        "净额": ["1.11亿", "-9225.10万"],
        "成交额": ["8.52亿", "5.03亿"],
    })
    out = data_layer._parse_market_fund_flow(df)
    assert out["600519"]["net_inflow_1d"] == pytest.approx(1.11e8)
    assert out["600519"]["net_inflow_5d"] is None, "即时净额禁止写入 net_inflow_5d"
    assert out["600519"]["flow_window"] == FLOW_WINDOW_1D
    assert out["600519"]["schema_version"] == FUND_FLOW_SCHEMA_VERSION


def test_constructors_never_put_1d_into_5d():
    rec = make_fund_flow_1d(0.06, 1.2e8)
    assert rec["net_inflow_1d"] == 1.2e8 and rec["net_inflow_5d"] is None
    rec5 = make_fund_flow_5d(0.05, 3.0e8, net_inflow_1d=1.0e8)
    assert rec5["net_inflow_5d"] == 3.0e8 and rec5["flow_window"] == FLOW_WINDOW_5D


# ---- 2. 评分端：阈值只认真 5d --------------------------------------------

def test_1d_value_does_not_trigger_5d_bonus():
    base = score_capital_flow(main_net_ratio=0.06, net_inflow_5d=None)
    with_1d = score_capital_flow(main_net_ratio=0.06, net_inflow_5d=None,
                                 net_inflow_1d=1.2e8)
    assert with_1d == base, "1 日净额不得触发 5 日 >1 亿的 +2 分"
    with_5d = score_capital_flow(main_net_ratio=0.06, net_inflow_5d=1.2e8)
    assert with_5d == base + 2.0


def test_missing_5d_is_not_zero_penalty():
    """缺失不按 0 分惩罚（与 P-114 缺失显式化一致）。"""
    missing = score_capital_flow(main_net_ratio=0.06, net_inflow_5d=None)
    zero = score_capital_flow(main_net_ratio=0.06, net_inflow_5d=0.0)
    assert missing == zero, "该子项缺失时跳过，不加分也不扣分"


# ---- 3. v1 lazy 迁移 ------------------------------------------------------

def test_v1_record_lazy_migrates_to_1d():
    legacy = {"main_net_ratio": 0.05, "net_inflow_5d": 3.0e8}
    rec = normalize_fund_flow(legacy)
    assert rec["net_inflow_1d"] == 3.0e8
    assert rec["net_inflow_5d"] is None
    assert rec["net_inflow_legacy_raw"] == 3.0e8
    assert rec["flow_window"] == FLOW_WINDOW_1D
    assert rec["schema_version"] == FUND_FLOW_SCHEMA_VERSION


def test_v2_record_keeps_true_5d():
    v2 = {"schema_version": 2, "main_net_ratio": 0.05,
          "net_inflow_5d": 3.0e8, "net_inflow_1d": 1.0e8, "flow_window": 5}
    rec = normalize_fund_flow(v2)
    assert rec["net_inflow_5d"] == 3.0e8
    assert rec["net_inflow_1d"] == 1.0e8


# ---- 4. AST 守卫：评分层不得读 legacy 字段 --------------------------------

def test_scorer_does_not_read_legacy_field():
    src = (ROOT / "lib" / "scoring" / "scorer.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "net_inflow_legacy_raw":
            pytest.fail("评分层禁止读取 net_inflow_legacy_raw（ADR-0039）")
        if isinstance(node, ast.Name) and node.id == "net_inflow_legacy_raw":
            pytest.fail("评分层禁止读取 net_inflow_legacy_raw（ADR-0039）")


def test_market_batch_source_has_no_5d_assignment():
    """生产端批量解析不得把净额写进 net_inflow_5d（AST 守卫）。"""
    src = (ROOT / "lib" / "data" / "data_layer.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef)
              and n.name == "_parse_market_fund_flow")
    for node in ast.walk(fn):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if (isinstance(key, ast.Constant) and key.value == "net_inflow_5d"):
                assert isinstance(value, ast.Constant) and value.value is None, (
                    "批量层只允许显式写 net_inflow_5d=None，不得写入净额"
                )
