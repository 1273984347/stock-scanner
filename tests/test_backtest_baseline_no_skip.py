"""backtest_baseline 失败链免检修复的自证判红（坑表 P-10 / first-principles-review §5.3）。

判据必须能区分：
1. 基线自身失败链 -> 判红（原 [WARN] skip 是空判据）
2. 基线全绿且当前一致 -> 判绿
3. --capture 遇失败链 -> 判红且不写基线
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/gates/backtest_baseline.py"

_spec = importlib.util.spec_from_file_location("backtest_baseline_gate", GATE)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _chains(ok: bool) -> dict:
    return {"chains": {"core_factor_backtest": {"ok": ok, "data": {"a": 1}, "error": "boom" if not ok else ""}}}


def test_failed_baseline_chain_turns_red(capsys):
    rc = mod.check(_chains(False), _chains(True))
    out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] chain core_factor_backtest: baseline itself failed" in out


def test_all_green_baseline_stays_green(capsys):
    rc = mod.check(_chains(True), _chains(True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "[PASS] chain core_factor_backtest: identical" in out


def test_capture_aborts_on_failed_chain(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(mod, "capture", lambda: _chains(False))
    target = tmp_path / "should_not_exist.json"
    rc = mod.main(["--capture", "--out", str(target)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] capture aborted" in out
    assert not target.exists()
