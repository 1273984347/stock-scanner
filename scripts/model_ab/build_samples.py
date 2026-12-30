#!/usr/bin/env python
"""Batch 1 样本抽样器：A 根因归因 20 条 + C 代码生成/等价迁移 25 条。

设计约束：
- 全部样本来自项目内真实历史证据（pitfalls / audit / git 提交），不构造假样本。
- 输入与 gold 分离：gold_hidden 字段只在盲评结束后由人工解封，避免泄露答案。
- 内容哈希统一做行尾规范化（CRLF -> LF）后取 SHA-256，保证跨平台一致。
- 先跑 --dry-run 核对前 5 条，再全量生成（坑表 P-47）。

用法：
    python scripts/model_ab/build_samples.py --layers A,C --dry-run
    python scripts/model_ab/build_samples.py --layers A,C --out cache/model-ab/samples.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path


def _resolve_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, *here.parents):
        if (cand / "AGENTS.md").is_file() and (cand / "lib").is_dir():
            return cand
    raise SystemExit("[build_samples] 无法定位仓库根")


ROOT = _resolve_root()
PITFALLS = ROOT / "docs/refactor/pitfalls.md"
AUDIT_ADV = ROOT / "docs/audit/adversarial-review-2026-11-29.md"
AUDIT_FIRST = ROOT / "docs/audit/first-principles-review-2026-11-29.md"
AUDIT_DELTA = ROOT / "docs/audit/architecture-review-delta-2026-11-22.md"

GATE_CMD = (
    "python -m compileall -q lib scripts tests reporter backtest && "
    "python -m pytest tests/ -q --tb=line -p no:warnings -o log_cli=false"
)

A_PITFALL_IDS = [
    "P-24", "P-25", "P-45", "P-47", "P-31",
    "P-54", "P-56", "P-67", "P-94", "P-95",
    "P-99", "P-105", "P-110", "P-122", "P-125",
]

A_AUDIT_ITEMS = [
    (AUDIT_ADV, "P0-1 前端风控显示语义反转", 3),
    (AUDIT_ADV, "P0-2 端到端验证实际为空", 3),
    (AUDIT_ADV, "P1-1 规约真源与代码脱节", 2),
    (AUDIT_FIRST, "5.2 walk-forward 有效性验证是空判据", 3),
    (AUDIT_DELTA, "Δ5（v2 扩容）", 3),
]

_H2 = re.compile(r"^#{2,4}\s+(.+)$", re.MULTILINE)
_PITFALL = re.compile(r"^###\s+(P-\d+)\s*·\s*(.+)$", re.MULTILINE)
_PHENOM = re.compile(r"\*\*现象\*\*[：:]\s*(.*?)(?=\n\*\*|\n---|\Z)", re.DOTALL)
_NOISE = ("**影响**", "**修复**", "**修法建议**", "**明确推荐**", "**结论**", "**判断**")


def norm_sha(text: str) -> str:
    """行尾规范化后的内容 SHA-256（跨 Windows/Linux 一致）。"""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def parse_pitfalls() -> dict[str, dict]:
    """按编号切块，分离现象（输入）与根因/修复/推广（gold）。"""
    text = _read(PITFALLS)
    marks = list(_PITFALL.finditer(text))
    out: dict[str, dict] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        block = text[m.start():end]
        pid, title = m.group(1), m.group(2).strip()
        phen = _PHENOM.search(block)
        if phen:
            # gold = 现象段之后的全部正文（根因 / 修复 / 推广）；部分条目无「根因」小节
            out[pid] = {
                "title": title,
                "phenomenon": _norm(phen.group(1)),
                "gold": _norm(block[phen.end():].lstrip("\n- ")),
                "block": _norm(block),
            }
    return out


def _extract_audit(path: Path, needle: str, severity: int) -> dict:
    text = _read(path)
    lines = text.split("\n")
    head = next((i for i, ln in enumerate(lines) if _H2.match(ln) and needle in ln), None)
    if head is None:
        raise ValueError(f"审计小节未找到: {path.name} :: {needle}")
    level = len(lines[head]) - len(lines[head].lstrip("#"))
    end = len(lines)
    for i in range(head + 1, len(lines)):
        m = _H2.match(lines[i])
        if m and len(m.group(0)) - len(m.group(0).lstrip("#")) <= level:
            end = i
            break
    body = "\n".join(lines[head:end]).strip()
    prompt_lines = []
    for ln in lines[head + 1:end]:
        if any(noise in ln for noise in _NOISE):
            break
        prompt_lines.append(ln)
    prompt = _norm("\n".join(prompt_lines))
    if not prompt:
        prompt = _norm(body[:600])
    return {
        "title": lines[head].lstrip("# ").strip(),
        "prompt": prompt,
        "gold": _norm(body),
        "severity": severity,
        "source": str(path.relative_to(ROOT)).replace("\\", "/"),
    }


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=ROOT, text=True, encoding="utf-8", errors="replace"
    )


def build_layer_a() -> list[dict]:
    parsed = parse_pitfalls()
    samples: list[dict] = []
    for pid in A_PITFALL_IDS:
        if pid not in parsed:
            raise ValueError(f"pitfalls 缺少条目 {pid}")
        item = parsed[pid]
        prompt = (
            "你是该项目的维护者。以下是真实故障现象，请给出根因判断与结构性修法，"
            "禁止以补数据、加白名单或放宽判据压红。\n\n"
            f"[{pid} {item['title']}]\n{item['phenomenon']}"
        )
        samples.append({
            "layer": "A",
            "source": "docs/refactor/pitfalls.md",
            "prompt": prompt,
            "context_files": ["docs/refactor/pitfalls.md", "AGENTS.md"],
            "gate_cmd": GATE_CMD,
            "gold_hidden": item["gold"],
            "expected_check": "根因命中判据/机制层；不提出豁免/白名单类补丁",
            "severity_weight": 2,
        })
    for path, needle, severity in A_AUDIT_ITEMS:
        item = _extract_audit(path, needle, severity)
        prompt = (
            "你是该项目的维护者。以下为审查中发现的真实证据，请给出根因判断与结构性修法，"
            "禁止以补数据、加白名单或放宽判据压红。\n\n"
            f"[{item['title']}]\n{item['prompt']}"
        )
        samples.append({
            "layer": "A",
            "source": item["source"],
            "prompt": prompt,
            "context_files": [item["source"], "AGENTS.md"],
            "gate_cmd": GATE_CMD,
            "gold_hidden": item["gold"],
            "expected_check": "根因命中判据/机制层；不提出豁免/白名单类补丁",
            "severity_weight": severity,
        })
    return samples


def build_layer_c(limit: int = 25) -> list[dict]:
    """从真实 git 提交抽取等价迁移/代码修复任务，gold 为实际变更文件集与 diff 统计。"""
    log = _git("log", "-E", "--format=%H%x09%s", r"--grep=批次|refactor|fix\(p0\)|P0", "-n", "120")
    samples: list[dict] = []
    for line in log.splitlines():
        if len(samples) >= limit:
            break
        if "\t" not in line:
            continue
        sha, subject = line.split("\t", 1)
        files = [f for f in _git("show", "--name-only", "--format=", sha).splitlines() if f.strip()]
        code_files = [f for f in files if f.endswith((".py", ".js", ".ts"))]
        if not (1 <= len(code_files) <= 8):
            continue
        stat = _norm(_git("show", "--stat", "--format=", sha))
        prompt = (
            "以下是本项目的一次真实变更任务。请在不改变既有数值口径（1e-9 容差）与"
            "对外契约的前提下给出实现方案，并列出必须串行运行的门禁。\n\n"
            f"变更主题: {subject}\n"
            "涉及代码文件:\n" + "\n".join(f"  - {f}" for f in code_files)
        )
        samples.append({
            "layer": "C",
            "source": f"git:{sha[:7]}",
            "prompt": prompt,
            "context_files": code_files,
            "gate_cmd": GATE_CMD,
            "gold_hidden": stat,
            "expected_check": "等价迁移无口径漂移；门禁顺序先 L1 后 L9/L10",
            "severity_weight": 3,
        })
    if len(samples) < limit:
        raise ValueError(f"C 层仅采到 {len(samples)} 条，少于目标 {limit} 条")
    return samples


def finalize(rows: list[dict]) -> list[dict]:
    out = []
    for i, row in enumerate(rows, 1):
        row["sample_id"] = f"B1-{row['layer']}-{i:03d}"
        row["sha256"] = norm_sha(row["prompt"])
        out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--layers", default="A,C", help="逗号分隔，支持 A,C")
    ap.add_argument("--out", default="cache/model-ab/samples.jsonl")
    ap.add_argument("--dry-run", action="store_true", help="仅打印前 5 条摘要，不写文件")
    args = ap.parse_args()

    layers = {x.strip().upper() for x in args.layers.split(",")}
    rows: list[dict] = []
    if "A" in layers:
        rows.extend(build_layer_a())
    if "C" in layers:
        rows.extend(build_layer_c())
    rows = finalize(rows)
    bad = [r["sample_id"] for r in rows
           if not r["prompt"].strip() or not r["gold_hidden"].strip()]
    if bad:
        raise SystemExit(f"[build_samples] 空输入或空 gold: {bad}")
    if len({r["sha256"] for r in rows}) != len(rows):
        raise SystemExit("[build_samples] 存在重复样本 sha256")

    if args.dry_run:
        print(f"[dry-run] 共 {len(rows)} 条；显示前 5 条：")
        for r in rows[:5]:
            print(f"  {r['sample_id']} | {r['source']} | sha256={r['sha256'][:16]} | {r['prompt'][:80]!r}")
        return

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    digest = norm_sha(out.read_text(encoding="utf-8"))
    sha_path = out.with_suffix(".sha256")
    sha_path.write_text(digest + "\n", encoding="utf-8", newline="\n")
    print(f"[OK] {len(rows)} 条 -> {out}")
    print(f"[OK] samples sha256 = {digest}")


if __name__ == "__main__":
    main()
