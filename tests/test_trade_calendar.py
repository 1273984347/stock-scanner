"""交易日历机器判据（架构评审 P0 修复批次，2026-11-20，坑表 P-108）

覆盖：
- 周末短路不触网、不读盘（conftest 默认禁网兜底：任何漏网打网即判红）
- 缓存命中：交易日 True / 合成节假日 False，且不刷网
- 缓存缺失 + 刷取成功：结果正确 + 落盘到隔离后的 tmp cache（P-80 写路径纪律）
- 刷取失败：显式退化为周末判断 + warning 留痕（不静默）+ 冷却期内不重复打网
- 损坏缓存按 miss 处理不崩溃
- 三处消费端（run.py 门 / daily_scan / scheduler）接线守卫：都吃同一真源
- 进程级单例按用例清零（P-100 纪律，autouse fixture）

patch 口径（RULES I4 / G2）：trade_calendar 自身的 ``_fetch_trade_days`` 在定义方 patch；
run.py 顶层绑定 → patch 使用方 ``run.is_trading_day``；
daily_scan / scheduler 函数内延迟 import → patch 定义方 ``lib.data.trade_calendar.is_trading_day``。

日志断言陷阱：tests/conftest.py 的 fileConfig 把 ``lib`` logger 配成 propagate=0
（自带 console handler）→ pytest caplog（挂在 root）**收不到任何 lib.* 记录**。
lib.* 的告警断言必须用直挂目标 logger 的 _ListHandler，caplog 只对根命名空间（如 run）有效。
"""

import inspect
import json
import logging
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lib.data import trade_calendar


class _ListHandler(logging.Handler):
    """直挂目标 logger 的记录收集器（绕开 conftest fileConfig 的 propagate=0）。"""

    def __init__(self):
        super().__init__()
        self.records: list = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture(autouse=True)
def _reset_calendar_singleton():
    """进程级单例按用例清零（P-100）。"""
    trade_calendar.reset_for_tests()
    yield
    trade_calendar.reset_for_tests()


def _cache_path() -> Path:
    from lib.data.data_layer import CACHE_DIR

    return Path(CACHE_DIR) / "calendar" / "trade_days.json"


def _seed_cache(days_iso: list) -> Path:
    """直接种缓存文件（走隔离后的 tmp cache root）。"""
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"updated": "2026-03-04", "source": "test", "trade_days": days_iso}),
        encoding="utf-8",
    )
    return path


# 合成日历：2026-03-02(一) 与 2026-03-04(三) 为交易日，03-03(二) 合成节假日，
# 覆盖到 03-04 —— 命中/节假日判定都不触网。
_SYNTHETIC_DAYS = ["2026-03-02", "2026-03-04"]
_MON = date(2026, 3, 2)
_SYNTH_HOLIDAY = date(2026, 3, 3)
_WED = date(2026, 3, 4)
_SAT = date(2026, 3, 7)
_SUN = date(2026, 3, 8)


def test_weekend_short_circuits_without_fetch_or_disk():
    fetch = MagicMock(side_effect=AssertionError("周末短路后不得触网"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", fetch)
        assert trade_calendar.is_trading_day(_SAT) is False
        assert trade_calendar.is_trading_day(_SUN) is False
    fetch.assert_not_called()
    assert not _cache_path().exists()  # 短路路径不产生任何 IO


def test_cached_calendar_hit_trading_and_holiday_without_fetch():
    _seed_cache(_SYNTHETIC_DAYS)
    fetch = MagicMock(side_effect=AssertionError("缓存覆盖当天不得刷网"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", fetch)
        assert trade_calendar.is_trading_day(_MON) is True
        assert trade_calendar.is_trading_day(_SYNTH_HOLIDAY) is False
    fetch.assert_not_called()


def test_cache_miss_fetch_success_writes_isolated_cache(tmp_path):
    calls = []

    def _fake_fetch():
        calls.append(1)
        return {date(2026, 3, 2), date(2026, 3, 3)}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", _fake_fetch)
        assert trade_calendar.is_trading_day(_MON) is True
        # 落盘必须落在 conftest 隔离后的 tmp root（P-80 纪律）
        path = _cache_path()
        assert path.exists() and path.parent.is_relative_to(tmp_path)
        # 第二次调用走进程单例，不再刷网
        assert trade_calendar.is_trading_day(date(2026, 3, 3)) is True
    assert len(calls) == 1


def test_fetch_failure_degrades_to_weekday_only_with_warning():
    handler = _ListHandler()
    trade_calendar.logger.addHandler(handler)

    def _boom():
        raise ConnectionError("calendar source down")

    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(trade_calendar, "_fetch_trade_days", _boom)
            # 工作日：显式退化放行（与历史兜底方向一致）
            assert trade_calendar.is_trading_day(_WED) is True
            # 周末：仍拒绝
            assert trade_calendar.is_trading_day(_SAT) is False
    finally:
        trade_calendar.logger.removeHandler(handler)
    assert any("退化为周末判断" in r.getMessage() for r in handler.records)


def test_refresh_cooldown_no_refetch_after_failure(caplog):
    calls = []

    def _boom():
        calls.append(1)
        raise ConnectionError("calendar source down")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", _boom)
        with caplog.at_level(logging.WARNING, logger="lib.data.trade_calendar"):
            assert trade_calendar.is_trading_day(_WED) is True
            assert trade_calendar.is_trading_day(_MON) is True
    assert len(calls) == 1  # 冷却期内第二次调用不再打网


def test_corrupt_cache_treated_as_miss():
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")

    handler = _ListHandler()
    trade_calendar.logger.addHandler(handler)

    def _boom():
        raise ConnectionError("calendar source down")

    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(trade_calendar, "_fetch_trade_days", _boom)
            assert trade_calendar.is_trading_day(_WED) is True
    finally:
        trade_calendar.logger.removeHandler(handler)
    assert any("缓存读取失败按 miss 处理" in r.getMessage() for r in handler.records)


def test_calendar_health_readonly():
    _seed_cache(_SYNTHETIC_DAYS)
    health = trade_calendar.calendar_health()
    assert health["cached_days"] == 2
    assert health["max_date"] == "2026-03-04"
    assert "calendar" in health["cache_file"]


# ---------------------------------------------------------------------------
# 消费端接线守卫：三处判定必须吃同一真源
# ---------------------------------------------------------------------------


def test_daily_scan_delegates_to_calendar():
    import scripts.daily_scan as daily_scan

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "is_trading_day", lambda: False)
        assert daily_scan._is_trading_day() is False
        mp.setattr(trade_calendar, "is_trading_day", lambda: True)
        assert daily_scan._is_trading_day() is True


def test_scheduler_delegates_to_calendar():
    from reporter import scheduler

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "is_trading_day", lambda: False)
        assert scheduler.is_trading_day() is False


def test_run_gate_blocks_on_non_trading_day(caplog):
    import run as run_module

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(run_module, "is_trading_day", lambda: False)
        with caplog.at_level(logging.WARNING, logger="run"):
            assert run_module._trading_day_gate(False) is False
            assert any("跳过盘后扫描" in r.message for r in caplog.records)


def test_run_gate_passes_on_trading_day():
    import run as run_module

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(run_module, "is_trading_day", lambda: True)
        assert run_module._trading_day_gate(False) is True


def test_run_gate_explicit_bypass_wins():
    import run as run_module

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(run_module, "is_trading_day", lambda: False)
        assert run_module._trading_day_gate(True) is True


def test_run_main_wires_gate_and_flag():
    """接线守卫：main() 必须消费交易日门与 --allow-non-trading-day（防未来漂移）。"""
    import run as run_module

    main_src = inspect.getsource(run_module.main)
    assert "_trading_day_gate(args.allow_non_trading_day)" in main_src
    assert "--allow-non-trading-day" in main_src


# ---------------------------------------------------------------------------
# --rebalance 交易日门（评审 P0-3 后半，批次 C5）：调仓产生真实交易动作，比扫描更危险
# ---------------------------------------------------------------------------


def test_rebalance_mode_gates_on_trading_day(monkeypatch):
    """非交易日直接返回——门在一切 I/O 之前，RebalanceScheduler 零触碰。"""
    import run as run_module
    from lib.strategy import rebalance_scheduler as rs

    monkeypatch.setattr(run_module, "is_trading_day", lambda: False)

    def _poison(*args, **kwargs):
        raise AssertionError("非交易日不得构造 RebalanceScheduler（零副作用）")

    monkeypatch.setattr(rs, "RebalanceScheduler", _poison)
    run_module.run_rebalance_mode("balanced", True)  # 不抛 = 门生效


def test_rebalance_mode_explicit_bypass_runs_scheduler(monkeypatch):
    """--allow-non-trading-day 旁路必须真的越过门（构造调度器 = 越过证明）。"""
    import run as run_module
    from lib.strategy import rebalance_scheduler as rs

    monkeypatch.setattr(run_module, "is_trading_day", lambda: False)

    def _poison(*args, **kwargs):
        raise AssertionError("越过交易日门后应构造 RebalanceScheduler")

    monkeypatch.setattr(rs, "RebalanceScheduler", _poison)
    with pytest.raises(AssertionError, match="越过交易日门"):
        run_module.run_rebalance_mode("balanced", True, allow_non_trading=True)


def test_run_main_wires_rebalance_gate_bypass():
    """接线守卫：main() 调仓调用必须透传 --allow-non-trading-day。"""
    import run as run_module

    assert "allow_non_trading=args.allow_non_trading_day" in inspect.getsource(run_module.main)


# ---- C16 挂账收口 / Δ2（2026-11-22）：preheat 预刷判据 ----

def test_preheat_refreshes_and_persists(monkeypatch):
    """preheat 无条件刷一次并落盘（调度链把瞬态首刷失败隔离在低价值任务里）。"""
    from datetime import date as _date
    days = {_date(2026, 1, d) for d in range(5, 20)} | {_date(2027, 1, 4)}
    monkeypatch.setattr(trade_calendar, "_fetch_trade_days", lambda: days)

    health = trade_calendar.preheat()

    assert health["cached_days"] == len(days)
    assert health["max_date"] == "2027-01-04"
    assert _cache_path().exists(), "preheat 必须把缓存落盘"


def test_preheat_failure_returns_health_without_raise(monkeypatch):
    """刷取失败不抛——返回 health 留痕（后续 is_trading_day 走既有降级链）。"""

    def boom():
        raise RuntimeError("transient network")

    monkeypatch.setattr(trade_calendar, "_fetch_trade_days", boom)
    health = trade_calendar.preheat()
    assert health["cached_days"] == 0
    assert health["refresh_cooldown_until_monotonic"] > 0, "失败必须进入冷却"


# ---- 2027 全年休市覆盖层（上交所 2026-12-23 公布安排）----

# A 股 2027 节假日工作日休市（周末日期由周末短路覆盖，另行断言）
_A_SHARE_2027_WEEKDAY_HOLIDAYS = [
    date(2027, 1, 1),                                     # 元旦
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
    date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),  # 春节
    date(2027, 4, 5),                                     # 清明
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),  # 劳动节
    date(2027, 6, 9),                                     # 端午
    date(2027, 9, 15),                                    # 中秋
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),
    date(2027, 10, 6), date(2027, 10, 7),                 # 国庆
]


def test_2027_a_share_holidays_non_trading_without_fetch():
    """已公布休市日在缓存缺失/未覆盖时也不得退化误判，且不触网。"""
    fetch = MagicMock(side_effect=AssertionError("休市覆盖层短路后不得触网"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", fetch)
        for d in _A_SHARE_2027_WEEKDAY_HOLIDAYS:
            assert trade_calendar.is_trading_day(d) is False, d
            assert trade_calendar.is_stock_connect_trading_day(d) is False, d
    fetch.assert_not_called()


def test_2027_adjusted_weekend_workdays_non_trading():
    """调休上班日不开市：5/8（六）、9/26（日）、10/9（六）为周末休市。"""
    for d in (date(2027, 5, 8), date(2027, 9, 26), date(2027, 10, 9)):
        assert trade_calendar.is_trading_day(d) is False, d
        assert trade_calendar.is_stock_connect_trading_day(d) is False, d


def test_2027_holiday_set_matches_announced_ranges():
    """覆盖层集合与公告区间逐日一致（含落在周末的节假日日期）。"""
    expected = set()
    for start, end in [
        (date(2027, 1, 1), date(2027, 1, 3)),
        (date(2027, 2, 5), date(2027, 2, 13)),
        (date(2027, 4, 3), date(2027, 4, 5)),
        (date(2027, 5, 1), date(2027, 5, 5)),
        (date(2027, 6, 9), date(2027, 6, 9)),
        (date(2027, 9, 15), date(2027, 9, 15)),
        (date(2027, 10, 1), date(2027, 10, 7)),
    ]:
        cur = start
        while cur <= end:
            expected.add(cur)
            cur = date.fromordinal(cur.toordinal() + 1)
    assert trade_calendar.A_SHARE_HOLIDAYS_2027 == expected


def test_2027_stock_connect_extra_pauses_a_share_still_trades():
    """港股通额外暂停日：港股通关、A 股照常（两层不互套）。"""
    extra = [
        date(2027, 3, 26), date(2027, 3, 29),   # 耶稣受难节/复活节
        date(2027, 5, 13),                       # 佛诞日
        date(2027, 7, 1),                        # 特区成立纪念日
        date(2027, 9, 16),                       # 中秋顺延
        date(2027, 10, 8),                       # 国庆/重阳顺延
        date(2027, 12, 27),                      # 圣诞
    ]
    # 种缓存把这些日子登记为 A 股交易日（覆盖到年末），判定不触网
    _seed_cache([d.isoformat() for d in extra] + ["2027-12-31"])
    fetch = MagicMock(side_effect=AssertionError("缓存覆盖时不得刷网"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trade_calendar, "_fetch_trade_days", fetch)
        for d in extra:
            assert trade_calendar.is_trading_day(d) is True, d
            assert trade_calendar.is_stock_connect_trading_day(d) is False, d
    fetch.assert_not_called()


def test_2027_stock_connect_half_day_pauses():
    """半日暂停：12/24、12/31 下午暂停，上午照常——日期粒度仍交易。"""
    _seed_cache(["2027-12-24", "2027-12-31"])
    for d in (date(2027, 12, 24), date(2027, 12, 31)):
        assert trade_calendar.is_stock_connect_half_day_pause(d) is True, d
        assert trade_calendar.is_trading_day(d) is True, d
        assert trade_calendar.is_stock_connect_trading_day(d) is True, d
    assert trade_calendar.is_stock_connect_half_day_pause(date(2027, 12, 23)) is False
