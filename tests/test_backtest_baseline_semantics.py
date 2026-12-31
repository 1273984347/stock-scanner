"""ADR-0040 门禁自证：L4 的 walk-forward 语义断言必须能判红。

坑表 P-56 教训：门禁只判"数值一致"时，占位 trades 也能长期全绿。
本文件用注入式构造证明新增语义断言真的会 FAIL，而不是装饰。
"""

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_gate():
    path = ROOT / "scripts" / "gates" / "backtest_baseline.py"
    spec = importlib.util.spec_from_file_location("backtest_baseline_gate", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backtest_baseline_gate"] = mod
    spec.loader.exec_module(mod)
    return mod


def _payload(contract):
    """构造最小可检查的 chains 结构。"""
    return {"chains": {
        "unified_modes": {
            "ok": True,
            "data": {
                "walk_forward": {
                    "ok": True,
                    "data": {"extra": {"trade_contract": contract}},
                },
                "simple": {"ok": True, "data": {"x": 1}},
            },
        },
    }}


def _base_contract(**over):
    c = {"schema_version": 1, "status_counts": {"insufficient_trades": 5},
         "placeholder_trade_found": False, "invalid_trades_found": False,
         "insufficient_rounds": 5, "rounds_count": 5}
    c.update(over)
    return c


def test_gate_passes_clean_contract():
    gate = _load_gate()
    base = _payload(_base_contract())
    cur = _payload(_base_contract())
    assert gate.check(base, cur) == 0


def test_gate_fails_on_placeholder_trades():
    gate = _load_gate()
    base = _payload(_base_contract())
    cur = _payload(_base_contract(placeholder_trade_found=True))
    assert gate.check(base, cur) == 1, "占位 trades 必须判红"


def test_gate_fails_on_invalid_trades():
    gate = _load_gate()
    base = _payload(_base_contract())
    cur = _payload(_base_contract(invalid_trades_found=True))
    assert gate.check(base, cur) == 1, "INVALID_TRADES 必须判红"


def test_gate_fails_on_wrong_schema_version():
    gate = _load_gate()
    base = _payload(_base_contract())
    cur = _payload(_base_contract(schema_version=0))
    assert gate.check(base, cur) == 1, "trade_contract schema 版本不符必须判红"
