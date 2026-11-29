"""宏观门控显示契约：后端枚举 == 前端契约，禁止手写状态名与 || 吞掉 0。

背景（2026-11-29 对抗性审查 P0-1）：
factors.py 的 BLOCK_NEW_RISK -> multiplier=0，前端却用 `(multiplier || 1)` 显示 100%；
ALLOW_REDUCED 被前端写成 REDUCE_RISK，减仓状态走 else 显示「风控通过」。
两侧散落必然漂移，因此把契约对齐做成机器判据。
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _backend_gate_map() -> dict:
    source = (ROOT / "factors.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "evaluate_macro_gate"
    )
    result = {}
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "MacroGate":
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords}
        state = ast.literal_eval(kwargs["state"])
        multiplier = ast.literal_eval(kwargs["position_multiplier"])
        result[state] = multiplier
    return result


def test_backend_states_match_frontend_contract():
    backend = _backend_gate_map()
    assert backend, "未能从 evaluate_macro_gate 提取门控状态"

    contract = (ROOT / "static/js/contracts/macro_gate.js").read_text(encoding="utf-8")
    frontend = set(re.findall(r"state: '(ALLOW_[A-Z_]+|BLOCK_[A-Z_]+)'", contract))
    assert frontend == set(backend), (
        f"门控枚举漂移：backend={set(backend)} frontend={frontend}"
    )
    # 0 是合法业务值，缺失才显示 --：契约必须用 nullish 判断
    assert "value == null" in contract, "percentText 必须区分 0 与缺失"


def test_no_legacy_state_literal_in_shipped_static():
    offenders = []
    for path in (ROOT / "static").rglob("*"):
        if not path.is_file() or path.suffix not in {".js", ".html"}:
            continue
        if "REDUCE_RISK" in path.read_text(encoding="utf-8", errors="ignore"):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"发现不存在的门控状态 REDUCE_RISK：{offenders}"


def test_display_consumers_use_contract_and_keep_zero():
    consumers = (
        "static/js/renderers/metrics.js",
        "static/js/renderers/risk.js",
        "static/js/apple_deck.js",
    )
    for rel in consumers:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "/js/contracts/macro_gate.js" in text, f"{rel} 未接入门控契约"
        assert "multiplier ||" not in text, f"{rel} 用 || 吞掉合法 multiplier=0"
        assert "exposure ||" not in text, f"{rel} 用 || 吞掉合法 exposure 值"

    risk = (ROOT / "static/js/renderers/risk.js").read_text(encoding="utf-8")
    assert "state === 'ALLOW_REDUCED'" in risk, "减仓状态仍会落入「风控通过」分支"
    assert "状态未知" in risk, "未知门控状态不得显示为风控通过"


def test_backend_zero_multiplier_is_preserved():
    assert _backend_gate_map()["BLOCK_NEW_RISK"] == 0
    assert _backend_gate_map()["ALLOW_REDUCED"] == 0.5
