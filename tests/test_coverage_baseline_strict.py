"""coverage_baseline --strict-uncovered 自证判红（坑表 P-10 / P-51）。

判据必须能区分「基线缺失模块」与「全部模块已纳管」：
1. 默认模式仍只 WARN（不破坏既有行为）
2. --strict-uncovered 对基线缺失模块判红
3. 补齐基线后 --strict-uncovered 判绿
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/gates/coverage_baseline.py"


def _cov(run_dir: Path) -> Path:
    path = run_dir / "coverage.json"
    path.write_text(json.dumps({
        "totals": {"percent_covered": 55.0, "num_statements": 20, "covered_lines": 11},
        "files": {
            "a.py": {"summary": {"percent_covered": 50.0, "num_statements": 10, "covered_lines": 5}},
            "b.py": {"summary": {"percent_covered": 60.0, "num_statements": 10, "covered_lines": 6}},
        },
    }), encoding="utf-8")
    return path


def _baseline(run_dir: Path, with_b: bool) -> Path:
    mods = {"a.py": {"pct": 50.0, "statements": 10, "covered_lines": 5}}
    if with_b:
        mods["b.py"] = {"pct": 60.0, "statements": 10, "covered_lines": 6}
    path = run_dir / ("baseline_full.json" if with_b else "baseline_partial.json")
    path.write_text(json.dumps({
        "schema_version": 1,
        "platforms": {"linux": {
            "total_pct": 55.0 if with_b else 50.0,
            "total_statements": 20 if with_b else 10,
            "covered_lines": 11 if with_b else 5,
            "modules": mods,
        }},
    }), encoding="utf-8")
    return path


def _check(cov: Path, base: Path, strict: bool) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(GATE), "--check", "--platform", "linux",
           "--coverage-file", str(cov), "--baseline", str(base)]
    if strict:
        cmd.append("--strict-uncovered")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def test_default_mode_only_warns(tmp_path: Path):
    r = _check(_cov(tmp_path), _baseline(tmp_path, False), strict=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[WARN] 1 module(s) have NO baseline entry" in r.stdout


def test_strict_uncovered_turns_red(tmp_path: Path):
    r = _check(_cov(tmp_path), _baseline(tmp_path, False), strict=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "[FAIL] 1 module(s) have NO baseline entry under --strict-uncovered" in r.stdout
    assert "b.py" in r.stdout


def test_strict_uncovered_passes_when_baseline_complete(tmp_path: Path):
    r = _check(_cov(tmp_path), _baseline(tmp_path, True), strict=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[PASS] coverage OK for 'linux'" in r.stdout
