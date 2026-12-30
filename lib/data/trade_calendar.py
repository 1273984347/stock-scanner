"""交易日历 —— A 股交易日判定的单一真源。

架构评审（docs/audit/architecture-review-2026-11-20.md）P0 修复批次引入。
此前交易日判定散落三处且全部失真（坑表 P-108）：
- ``scripts/daily_scan.py`` 硬编码 ``D:/TDX/vipdoc/sh/lday_4/sh600000.day``——该包
  2026-11 起停更（``update_tdx_data.py`` 注释禁用）且目录已随 ADR-0017 删除，
  文件缺失时兜底「仅跳过周末」→ **节假日的工作日照常跑、推陈旧信号**；
- ``reporter/scheduler.py`` 只看周末 → 晨报/策略报告节假日照推；
- ``run.py`` 盘后扫描无任何交易日门。

数据源：akshare 新浪交易日历（``tool_trade_date_hist_sina``，覆盖 1990-12-19 至
当年年末，含全年已排定交易日）。本地 JSON 缓存 + 挂起守卫（ADR-0019 daemon 模式）
+ 失败显式退化：日历缺失/未覆盖当天时退化为「仅跳过周末」并 **warning 留痕**，
绝不静默。

写路径纪律：缓存文件派生自 ``data_layer.CACHE_DIR``（调用时取值）——conftest
``_isolate_repo_cache_dirs`` 重定向该属性后，测试写路径自动落 tmp（坑表 P-80）。
"""

import json
import logging
import os
import threading
import time
from datetime import date
from pathlib import Path
from typing import Optional, Set

import pandas as pd

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 2027 年已公布休市安排（显式覆盖层）
#
# 来源：上海证券交易所 2026-12-23《2027 年部分节假日休市安排》
# （上证函〔2026〕4229 号）与同日《2027 年沪港通下港股通交易日安排》
# （中投信〔2026〕70 号）。新浪日历缓存未覆盖 2027 年时 is_trading_day
# 会退化为「仅跳过周末」，节假日工作日将被误判为交易日；本覆盖层在
# 缓存/刷取之前短路已公布休市日，退化路径也不再误判。日期以交易所
# 公布为准，不自行推算调休：5/8（六）、9/26（日）、10/9（六）为周末
# 休市（调休上班日不开市），由周末短路覆盖，测试锁死。
# ---------------------------------------------------------------------------

def _closed_range(start: date, end: date) -> Set[date]:
    days = set()
    cur = start
    while cur <= end:
        days.add(cur)
        cur = date.fromordinal(cur.toordinal() + 1)
    return days


# A 股 2027 全年休市（节假日期间，含落在周末的日期，与公告区间一致）
A_SHARE_HOLIDAYS_2027: Set[date] = frozenset().union(
    _closed_range(date(2027, 1, 1), date(2027, 1, 3)),    # 元旦
    _closed_range(date(2027, 2, 5), date(2027, 2, 13)),   # 春节
    _closed_range(date(2027, 4, 3), date(2027, 4, 5)),    # 清明节
    _closed_range(date(2027, 5, 1), date(2027, 5, 5)),    # 劳动节
    _closed_range(date(2027, 6, 9), date(2027, 6, 9)),    # 端午节
    _closed_range(date(2027, 9, 15), date(2027, 9, 15)),  # 中秋节
    _closed_range(date(2027, 10, 1), date(2027, 10, 7)),  # 国庆节
)

# 已公布休市覆盖层（按年增补；A 股判定只吃这一层，不吃港股通暂停）
KNOWN_A_SHARE_HOLIDAYS: Set[date] = frozenset(A_SHARE_HOLIDAYS_2027)

# 港股通在 A 股交易日额外全天暂停（香港假期，与 A 股休市分开建模，
# 绝不套用到 A 股扫描）：耶稣受难节/复活节 3/26、3/29（3/27-28 为周末），
# 佛诞日 5/13，特区成立纪念日 7/1，中秋顺延 9/16，国庆/重阳顺延 10/8，
# 圣诞 12/27（12/25-26 为周末）。
STOCK_CONNECT_EXTRA_CLOSED_2027: Set[date] = frozenset({
    date(2027, 3, 26), date(2027, 3, 29),
    date(2027, 5, 13),
    date(2027, 7, 1),
    date(2027, 9, 16),
    date(2027, 10, 8),
    date(2027, 12, 27),
})

# 港股通半日暂停（下午不提供服务，上午照常）：圣诞前夕 12/24、新年前夕
# 12/31。日期粒度判定仍为交易日，调用方需区分时段时查此集合。
STOCK_CONNECT_HALF_DAY_PAUSES_2027: Set[date] = frozenset({
    date(2027, 12, 24),
    date(2027, 12, 31),
})

# 挂起守卫：新浪日历接口无显式超时承诺，照 ADR-0019 模式 daemon 线程 join。
_CALENDAR_FETCH_TIMEOUT_S = 15.0
# 刷取失败后的进程内冷却，冷却期内不再打网（ADR-0018 负路径标记同型）。
_REFRESH_RETRY_INTERVAL_S = 300.0

_lock = threading.Lock()
# 进程级单例（坑表 P-100 纪律：测试经 reset_for_tests() 按用例清零）。
_trade_days: Optional[Set[date]] = None
_max_day: Optional[date] = None
_last_refresh_fail_monotonic: float = float("-inf")  # 哨兵：从未失败（monotonic 在 Linux 是开机秒数，0.0 会被误判冷却中）


def reset_for_tests() -> None:
    """清零进程级单例状态（P-100：进程级单例必须按用例清零）。"""
    global _trade_days, _max_day, _last_refresh_fail_monotonic
    _trade_days = None
    _max_day = None
    _last_refresh_fail_monotonic = float("-inf")


def _cache_file() -> Path:
    """缓存文件路径 —— 调用时取 ``data_layer.CACHE_DIR``（继承 conftest 隔离）。"""
    from lib.data.data_layer import CACHE_DIR

    return Path(CACHE_DIR) / "calendar" / "trade_days.json"


def _fetch_trade_days() -> Set[date]:
    """拉取新浪交易日历；超时/网络错误/解析失败一律抛异常，由调用方决策。

    守卫模式与 ``data_source_registry._call_source_with_timeout`` 同源（ADR-0019）：
    daemon 线程 join 超时不 kill（泄漏线程随进程回收），超时计为本次失败。
    """
    import akshare as ak

    def _call() -> Set[date]:
        df = ak.tool_trade_date_hist_sina()
        col = "trade_date" if "trade_date" in df.columns else df.columns[0]
        return set(pd.to_datetime(df[col]).dt.date.unique())

    box: dict = {}

    def _runner() -> None:
        try:
            box["days"] = _call()
        except BaseException as exc:  # noqa: BLE001 —— 与 registry 超时守卫同口径
            box["error"] = exc

    t = threading.Thread(target=_runner, daemon=True, name="trade-calendar-fetch")
    t.start()
    t.join(_CALENDAR_FETCH_TIMEOUT_S)
    if t.is_alive():
        raise TimeoutError(
            f"trade calendar fetch timed out after {_CALENDAR_FETCH_TIMEOUT_S}s (hang)"
        )
    if "error" in box:
        raise box["error"]
    return box["days"]


def _write_cache(days: Set[date]) -> None:
    """原子写缓存（tmp + os.replace，config.write_config_overrides 同型）。"""
    path = _cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated": date.today().isoformat(),
        "source": "akshare.tool_trade_date_hist_sina",
        "trade_days": sorted(d.isoformat() for d in days),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _load_from_disk() -> bool:
    """读盘填充进程单例；文件缺失/损坏返回 False（不抛，由上层走刷取/退化）。"""
    global _trade_days, _max_day
    try:
        path = _cache_file()
        if not path.exists():
            return False
        payload = json.loads(path.read_text(encoding="utf-8"))
        days = {date.fromisoformat(s) for s in payload["trade_days"]}
        if not days:
            return False
        _trade_days = days
        _max_day = max(days)
        return True
    except Exception as exc:  # noqa: BLE001 —— 损坏缓存按 miss 处理，与 data_layer 同语义
        logger.warning("trade_calendar: 缓存读取失败按 miss 处理: %s", exc)
        return False


def _refresh_locked() -> bool:
    """刷取并落盘（调用方须已持锁）；失败记冷却时间戳并 warning。"""
    global _trade_days, _max_day, _last_refresh_fail_monotonic
    try:
        days = _fetch_trade_days()
    except Exception as exc:  # noqa: BLE001
        _last_refresh_fail_monotonic = time.monotonic()
        logger.warning("trade_calendar: 刷取失败（%.0fs 冷却内不重试）: %s",
                       _REFRESH_RETRY_INTERVAL_S, exc)
        return False
    _trade_days = days
    _max_day = max(days)
    try:
        _write_cache(days)
    except OSError as exc:
        # 落盘失败不影响本次判定（内存单例已可用），仅留痕
        logger.warning("trade_calendar: 缓存落盘失败（内存态可用）: %s", exc)
    return True


def is_trading_day(d: Optional[date] = None) -> bool:
    """判断 ``d``（默认今天）是否为 A 股交易日。

    降级链：周末短路 → 进程单例 → 磁盘缓存 → 刷一次 → 仍不覆盖则
    **显式退化**为「仅跳过周末」（工作日按交易日放行）并 warning。
    退化方向与历史兜底一致（不改变行为），区别是留痕且可观测。
    """
    target = d or date.today()
    if target.weekday() >= 5:
        return False
    if target in KNOWN_A_SHARE_HOLIDAYS:
        return False

    with _lock:
        if _trade_days is None:
            _load_from_disk()
        if _trade_days is not None and _max_day >= target:
            return target in _trade_days

        # 缓存缺失或未覆盖 target：冷却外刷一次
        if time.monotonic() - _last_refresh_fail_monotonic >= _REFRESH_RETRY_INTERVAL_S:
            _refresh_locked()
        if _trade_days is not None and _max_day >= target:
            return target in _trade_days

        logger.warning(
            "trade_calendar: 日历缺失或未覆盖 %s（缓存 max=%s），"
            "退化为周末判断（工作日按交易日放行）",
            target.isoformat(),
            _max_day.isoformat() if _max_day else None,
        )
        return True


def calendar_health() -> dict:
    """观测出口：供心跳哨兵/运维端点查询日历新鲜度（只读，不触发刷网）。"""
    with _lock:
        if _trade_days is None:
            _load_from_disk()
        return {
            "cached_days": len(_trade_days) if _trade_days else 0,
            "max_date": _max_day.isoformat() if _max_day else None,
            "cache_file": str(_cache_file()),
            "refresh_cooldown_until_monotonic": (
                max(0.0, _last_refresh_fail_monotonic + _REFRESH_RETRY_INTERVAL_S)
            ),
        }


def preheat() -> dict:
    """预刷日历缓存（调度任务用，C16 挂账收口，2026-11-22）：无条件强制刷一次。

    新进程首刷可能瞬态失败（15s 超时 → 300s 冷却，C16 断网演练实测）；
    bootstrap 的 StoreDataSync 链在同步/晨报前先调一次，把瞬态失败隔离在
    低价值任务里（失败不抛——返回 calendar_health() 留痕到任务日志，后续
    is_trading_day 走既有降级链并 warning）。
    """
    with _lock:
        _load_from_disk()
        _refresh_locked()
    return calendar_health()


def is_stock_connect_trading_day(d: Optional[date] = None) -> bool:
    """判断 ``d``（默认今天）港股通是否提供服务（全天口径）。

    港股通在 A 股交易日提供服务，另有香港假期额外暂停——两层分开：
    A 股休市日港股通必然暂停；港股通额外暂停日 A 股照常交易，
    本函数只影响港股通判定，不改变 is_trading_day。
    半日暂停日（STOCK_CONNECT_HALF_DAY_PAUSES_2027）上午照常，
    日期粒度返回 True，时段区分由调用方查半日集合。
    """
    target = d or date.today()
    if target in STOCK_CONNECT_EXTRA_CLOSED_2027:
        return False
    return is_trading_day(target)


def is_stock_connect_half_day_pause(d: Optional[date] = None) -> bool:
    """判断 ``d`` 是否为港股通半日暂停日（下午不提供服务）。"""
    target = d or date.today()
    return target in STOCK_CONNECT_HALF_DAY_PAUSES_2027
