"""飞书推送字段边界 —— ADR-0038 的机器判据载体。

设计要点（勿改）：
- ALLOW = 可发字段；DENY = 拒发字段；**先剔除 DENY，再取 ALLOW**（拒绝优先）。
- 候选代码是策略输出，不是持仓明细；持仓/账户类字段一律拒发。
- 消息构造必须经 sanitize_row()，禁止直接拼接 DataFrame 原始列。
"""

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

#: 允许进入飞书推送文本的字段（ADR-0038 D1）
ALLOW_FIELDS: Sequence[str] = (
    "代码", "名称", "策略", "综合评分", "评级",
)

#: 拒发字段（命中即排除，ALLOW 不得覆盖）
DENY_FIELDS: Sequence[str] = (
    "成本价", "持仓量", "持仓成本", "账户", "api_key", "本地路径",
)

#: 消息体长度上限（飞书 text 消息的经验安全界）
MAX_MESSAGE_CHARS = 4000

#: 每策略展示的候选数量上限
DEFAULT_TOP_N = 10


def sanitize_row(row: Mapping[str, Any],
                 allow: Iterable[str] = ALLOW_FIELDS,
                 deny: Iterable[str] = DENY_FIELDS) -> Dict[str, str]:
    """按白名单提取可发字段，DENY 优先。

    - 只处理 ALLOW 中的字段；DENY 命中直接跳过。
    - 值统一转字符串：float 保留 2 位，其余 str()；
      不做任何 HTML 渲染（飞书 text 消息，非富文本）。
    """
    allow_set = set(allow)
    deny_set = set(deny)
    out: Dict[str, str] = {}
    for key in allow_set & deny_set:
        # 同一字段同时出现在两侧 = 契约错误，按拒绝优先处理
        allow_set.discard(key)
    for key, val in row.items():
        if key not in allow_set or key in deny_set:
            continue
        if isinstance(val, float):
            out[key] = f"{val:.2f}"
        elif val is None:
            out[key] = "--"
        else:
            out[key] = str(val)
    return out


def format_allowed_row(row: Mapping[str, Any],
                       top_n: int = DEFAULT_TOP_N) -> Optional[str]:
    """把一行候选格式化为推送文本；无可发字段返回 None。"""
    clean = sanitize_row(row)
    if not clean:
        return None
    parts: List[str] = []
    for key in ALLOW_FIELDS:
        if key in clean:
            parts.append(f"{key}:{clean[key]}")
    return " | ".join(parts)


def truncate_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """超长截断并显式标注，避免静默丢标的。"""
    if len(text) <= limit:
        return text
    suffix = "\n…已截断（超出推送长度上限）"
    return text[:max(0, limit - len(suffix))] + suffix


__all__ = [
    "ALLOW_FIELDS", "DENY_FIELDS", "MAX_MESSAGE_CHARS", "DEFAULT_TOP_N",
    "sanitize_row", "format_allowed_row", "truncate_message",
]
