#!/usr/bin/env python
"""影子执行器：固定 commit / 数据快照 / CPU 限流，记录旧/新模型逐条产出并导出盲评集。

模式：
- record：导入离线产出（--answers，每行 {"sample_id": ..., "output": ...}），零 API 调用。
- external：调用 OpenAI 兼容端点（必须显式 --allow-external）；密钥只从环境变量读取，不落盘。
- blind-export：去掉 model / source / gold_hidden 并打序，导出盲评集与解封映射。

用法：
    python scripts/model_ab/run_shadow.py --mode record --model old --answers cache/model-ab/gold/old.jsonl
    python scripts/model_ab/run_shadow.py --mode blind-export
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "2")


def _resolve_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, *here.parents):
        if (cand / "AGENTS.md").is_file() and (cand / "lib").is_dir():
            return cand
    raise SystemExit("[run_shadow] 无法定位仓库根")


ROOT = _resolve_root()
BASE = ROOT / "cache/model-ab"
SAMPLES = BASE / "samples.jsonl"


def _norm_sha(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=ROOT, text=True, encoding="utf-8", errors="replace"
    ).strip()


def _load_samples(layer: str = "") -> list[dict]:
    if not SAMPLES.is_file():
        raise SystemExit(f"[run_shadow] 样本集不存在: {SAMPLES}")
    expected = SAMPLES.with_suffix(".sha256").read_text(encoding="utf-8").strip()
    actual = _norm_sha(SAMPLES.read_text(encoding="utf-8"))
    if actual != expected:
        raise SystemExit(f"[run_shadow] 样本集 SHA256 漂移: {expected} != {actual}")
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if not layer or r["layer"] == layer.upper()]


def _run_meta(model: str, samples: list[dict], layer: str = "", note: str = "") -> dict:
    manifest = ROOT / "data/store/manifest.json"
    return {
        "model": model,
        "layer_scope": layer.upper() or "ALL",
        "identity_note": note,
        "head": _git("rev-parse", "HEAD"),
        "manifest_sha256": _norm_sha(manifest.read_text(encoding="utf-8")) if manifest.is_file() else None,
        "samples_sha256": _norm_sha(SAMPLES.read_text(encoding="utf-8")),
        "sample_count": len(samples),
        "cpu_limit": {k: os.environ.get(k) for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")},
        "python": sys.version.split()[0],
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def mode_record(model: str, answers: Path, samples: list[dict], layer: str = "", note: str = "") -> None:
    rows = [json.loads(l) for l in answers.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_id = {r["sample_id"]: r for r in rows}
    ids = {s["sample_id"] for s in samples}
    missing = sorted(ids - set(by_id))
    extra = sorted(set(by_id) - ids)
    if missing or extra:
        raise SystemExit(f"[run_shadow] 产出与样本集不匹配: missing={missing[:5]} extra={extra[:5]}")
    out_rows = []
    for s in samples:
        ans = by_id[s["sample_id"]]
        output = str(ans.get("output", "")).strip()
        if not output:
            raise SystemExit(f"[run_shadow] 空产出: {s['sample_id']}")
        out_rows.append({
            "sample_id": s["sample_id"],
            "layer": s["layer"],
            "model": model,
            "input_sha256": s["sha256"],
            "output": output,
            "duration_s": float(ans.get("duration_s", 0.0)),
            "input_tokens": int(ans.get("input_tokens", 0)),
            "output_tokens": int(ans.get("output_tokens", 0)),
            "cost_cny": float(ans.get("cost_cny", 0.0)),
            "gate_exit_code": ans.get("gate_exit_code"),
            "error": ans.get("error"),
        })
    dest = BASE / "runs" / model
    dest.mkdir(parents=True, exist_ok=True)
    _write_jsonl(dest / "outputs.jsonl", out_rows)
    (dest / "run_meta.json").write_text(
        json.dumps(_run_meta(model, samples, layer, note), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n",
    )
    print(f"[OK] record {len(out_rows)} 条 -> {dest}")


def mode_external(model: str, endpoint: str, api_key: str, samples: list[dict], layer: str = "", note: str = "") -> None:
    import requests
    out_rows = []
    for s in samples:
        t0 = time.monotonic()
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": s["prompt"]}],
                "temperature": 0.3,
                "max_tokens": 1200,
            },
            timeout=60,
        )
        duration = time.monotonic() - t0
        resp.raise_for_status()
        data = resp.json()
        output = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        out_rows.append({
            "sample_id": s["sample_id"],
            "layer": s["layer"],
            "model": model,
            "input_sha256": s["sha256"],
            "output": output,
            "duration_s": round(duration, 3),
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "cost_cny": 0.0,
            "gate_exit_code": None,
            "error": None,
        })
    dest = BASE / "runs" / model
    dest.mkdir(parents=True, exist_ok=True)
    _write_jsonl(dest / "outputs.jsonl", out_rows)
    (dest / "run_meta.json").write_text(
        json.dumps(_run_meta(model, samples, layer, note), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n",
    )
    print(f"[OK] external {len(out_rows)} 条 -> {dest}")


def mode_blind_export(samples: list[dict]) -> None:
    runs = BASE / "runs"
    if not runs.is_dir():
        raise SystemExit("[run_shadow] 尚无 runs 目录")
    pairs = []
    for model_dir in sorted(p for p in runs.iterdir() if p.is_dir()):
        out_file = model_dir / "outputs.jsonl"
        if not out_file.is_file():
            continue
        outputs = {r["sample_id"]: r for r in (
            json.loads(l) for l in out_file.read_text(encoding="utf-8").splitlines() if l.strip()
        )}
        for s in samples:
            ans = outputs.get(s["sample_id"])
            if ans:
                pairs.append({
                    "sample_id": s["sample_id"],
                    "layer": s["layer"],
                    "prompt": s["prompt"],
                    "output": ans["output"],
                    "duration_s": ans["duration_s"],
                    "cost_cny": ans["cost_cny"],
                    "_model": model_dir.name,
                })
    if not pairs:
        raise SystemExit("[run_shadow] 无可导出的双端产出")
    random.Random(20261230).shuffle(pairs)
    key = {p["sample_id"]: p["_model"] for p in pairs}
    blind = [{k: v for k, v in p.items() if k != "_model"} for p in pairs]
    blind_dir = BASE / "blind"
    blind_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(blind_dir / "samples_blind.jsonl", blind)
    (blind_dir / "key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"[OK] blind {len(blind)} 条 -> {blind_dir}（解封映射须在评分完成后读取）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=("record", "external", "blind-export"))
    ap.add_argument("--model", default="old")
    ap.add_argument("--layer", default="", help="仅处理指定层（A / C），留空为全部 45 条")
    ap.add_argument("--note", default="", help="写入 run_meta.identity_note 的模型身份/对照有效性说明")
    ap.add_argument("--answers", type=Path, help="record 模式：离线产出 JSONL")
    ap.add_argument("--endpoint", default=os.environ.get("LLM_API_BASE_URL", ""))
    ap.add_argument("--api-key", default=os.environ.get("SHADOW_API_KEY", ""))
    ap.add_argument("--allow-external", action="store_true")
    args = ap.parse_args()

    samples = _load_samples(args.layer)
    if args.mode == "record":
        if not args.answers:
            raise SystemExit("[run_shadow] record 模式需要 --answers")
        mode_record(args.model, args.answers, samples, args.layer, args.note)
    elif args.mode == "external":
        if not args.allow_external:
            raise SystemExit("[run_shadow] external 模式必须显式 --allow-external")
        if not args.endpoint or not args.api_key:
            raise SystemExit("[run_shadow] 缺少 --endpoint 或 --api-key（从环境变量读取）")
        mode_external(args.model, args.endpoint, args.api_key, samples, args.layer, args.note)
    else:
        mode_blind_export(_load_samples())


if __name__ == "__main__":
    main()
