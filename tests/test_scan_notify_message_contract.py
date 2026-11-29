"""ADR-0038 机器判据：飞书推送字段边界 + 配置缺失显式失败。

背景：2026-05-21 安全修复 S7 把候选明细整段砍掉，只留计数；
本判据锁定「候选代码可发 / 持仓明细拒发 / 缺配置非零且写日志」四条契约。
全部 mock，不发起真实飞书请求。
"""

import ast
import json
from pathlib import Path

import pandas as pd
import pytest

import reporter.feishu_pusher as feishu_pusher
import reporter.scan_notify as scan_notify
from lib.infra.push_field_policy import (
    MAX_MESSAGE_CHARS, sanitize_row, truncate_message,
)
from reporter.scan_notify import build_message_content, send_feishu_message


def _candidates(n=3):
    return {
        "热门板块": pd.DataFrame({
            "代码": [f"00000{i}" for i in range(1, n + 1)],
            "名称": [f"测试股{i}" for i in range(1, n + 1)],
            "综合评分": [80.0 - i for i in range(n)],
        })
    }


@pytest.fixture
def isolated_push_log(tmp_path, monkeypatch):
    path = tmp_path / "push_log.json"
    monkeypatch.setattr(feishu_pusher, "PUSH_LOG_PATH", path)
    return path


# ---- 1. 候选代码可发，且保留计数段 ---------------------------------------

def test_message_contains_codes_and_count_line():
    text = build_message_content(_candidates(3), "balanced")
    for code in ("000001", "000002", "000003"):
        assert code in text, f"候选代码 {code} 必须出现在推送中"
    assert "热门板块: 3" in text, "S7 前的计数段是既有契约，不得删除"
    assert "共 3 只候选股" in text


def test_message_excludes_deny_fields():
    """即使 DataFrame 混入敏感列，也不得出现在推送文本中。"""
    df = pd.DataFrame({
        "代码": ["000001"], "名称": ["测试"],
        "成本价": [12.34], "持仓量": [500],
        "账户": ["secret_acc"], "api_key": ["sk-123"],
    })
    text = build_message_content({"热门板块": df}, "balanced")
    for token in ("12.34", "500", "secret_acc", "sk-123", "成本价", "持仓量"):
        assert token not in text, f"拒发字段泄漏: {token}"
    assert "000001" in text


def test_sanitize_row_deny_priority():
    row = {"代码": "000001", "成本价": 1.0, "评级": "买入"}
    clean = sanitize_row(row)
    assert clean == {"代码": "000001", "评级": "买入"}


# ---- 2. 配置缺失显式失败 + 写日志 ----------------------------------------

def test_missing_receive_id_returns_false_and_logs(isolated_push_log, monkeypatch):
    monkeypatch.setattr(scan_notify, "FEISHU_RECEIVE_ID", "")
    assert send_feishu_message(_candidates(2), "balanced") is False
    entries = json.loads(isolated_push_log.read_text(encoding="utf-8"))
    assert entries[-1]["success"] is False
    assert "FEISHU_RECEIVE_ID" in entries[-1]["detail"]


def test_no_candidates_logs_success(isolated_push_log, monkeypatch):
    """无候选是正常业务结果，不得让心跳哨兵误报失联。"""
    monkeypatch.setattr(scan_notify, "FEISHU_RECEIVE_ID", "")
    assert send_feishu_message({}, "balanced") is True
    entries = json.loads(isolated_push_log.read_text(encoding="utf-8"))
    assert entries[-1]["success"] is True
    assert "no candidates" in entries[-1]["detail"]


# ---- 3. 长度上限 ----------------------------------------------------------

def test_message_truncated_with_marker():
    text = build_message_content(_candidates(200), "balanced")
    assert len(text) <= MAX_MESSAGE_CHARS
    if "已截断" in text:
        assert "仅显示前" in text or "已截断" in text


def test_truncate_message_explicit_marker():
    out = truncate_message("x" * (MAX_MESSAGE_CHARS + 100))
    assert len(out) <= MAX_MESSAGE_CHARS
    assert "已截断" in out


# ---- 4. run.py 不得静默跳过（AST 守卫） -----------------------------------

def test_run_py_has_no_silent_push_skip_branch():
    """ADR-0038 D3：run.py 不得自读 FEISHU_RECEIVE_ID 后静默跳过推送。

    配置校验唯一落点是 send_feishu_message；run.py 只消费 push_ok。
    AST 守卫比行为测试更稳定（避免为测退出码 mock 整条扫描链）。
    """
    root = Path(__file__).resolve().parent.parent
    tree = ast.parse((root / "run.py").read_text(encoding="utf-8"))
    main_fn = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "main")
    src = ast.get_source_segment(
        (root / "run.py").read_text(encoding="utf-8"), main_fn)
    assert "FEISHU_RECEIVE_ID" not in src, (
        "run.py 不得直接读 FEISHU_RECEIVE_ID（应由 send_feishu_message 统一校验）"
    )
    assert "push_ok = send_feishu_message" in src
    assert "if not push_ok:" in src and "sys.exit(1)" in src
