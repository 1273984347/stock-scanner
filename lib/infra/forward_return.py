"""前瞻收益计算 —— ADR-0040 的唯一口径真源。

历史缺陷：walk-forward 的 strategy_fn 用「信号日及之前」的收盘价算收益，
注释却写「信号日后的 5 日收益」。本模块把正确窗口固定为：

    entry = signal_idx + 1
    exit  = signal_idx + horizon + 1
    ret   = close[exit] / close[entry] - 1

即「T+1 买入、持有 horizon 个交易日」，与 ML 侧
`pct_change(N).shift(-N)` / `[i+1, i+offset+1]` 的口径严格一致。

尾部不足标 truncated 并返回 None —— 禁止回退到同期窗口。
ML 侧的 _compute_forward_returns 与 walk-forward 共用本实现，不复制算法。
"""

from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np


@dataclass(frozen=True)
class ForwardReturn:
    value: Optional[float]
    entry_idx: int
    exit_idx: Optional[int]
    truncated: bool = False

    @property
    def valid(self) -> bool:
        return self.value is not None and not self.truncated


def compute_forward_return(close: Sequence[float], signal_idx: int,
                           horizon: int = 5) -> ForwardReturn:
    """从 signal_idx 之后开始计算 horizon 日前瞻收益。

    - entry = signal_idx + 1（不含信号日收盘价，T+1 买入）
    - exit  = signal_idx + horizon + 1（持有 horizon 个交易日）
    - 尾部不足 ⇒ truncated=True、value=None
    """
    if signal_idx < 0 or horizon <= 0:
        return ForwardReturn(None, signal_idx + 1, None, True)
    n = len(close)
    entry = signal_idx + 1
    exit_ = signal_idx + horizon + 1
    if entry >= n or exit_ >= n:
        return ForwardReturn(None, entry, None, True)
    arr = np.asarray(close, dtype=float)
    entry_price = arr[entry]
    exit_price = arr[exit_]
    if entry_price <= 0 or not np.isfinite(entry_price) or not np.isfinite(exit_price):
        return ForwardReturn(None, entry, exit_, True)
    return ForwardReturn(float(exit_price / entry_price - 1.0), entry, exit_, False)


def compute_forward_returns_array(close: Sequence[float],
                                  horizons: Sequence[int] = (5, 10, 20)
                                  ) -> dict:
    """批量接口（供 ML 侧复用），返回 {fwd_5d: np.ndarray, ...}。

    与历史 `lib/ml/ml_data.py::_compute_forward_returns` 的窗口语义一致：
    `[i+1, i+offset+1]`；越界为 NaN。
    """
    arr = np.asarray(close, dtype=float)
    n = len(arr)
    out = {}
    for label, offset in ((f"fwd_{h}d", h) for h in horizons):
        values = np.full(n, np.nan)
        for i in range(n):
            r = compute_forward_return(arr, i, offset)
            if r.valid:
                values[i] = r.value
        out[label] = values
    return out


__all__ = ["ForwardReturn", "compute_forward_return", "compute_forward_returns_array"]
