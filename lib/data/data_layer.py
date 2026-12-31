from lib.data.data_utils import to_float

"""数据层：多源数据获取、缓存、限流"""
import os
import json
import akshare as ak
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (get_config, TDX_DATA_PATH as _CFG_TDX_DATA_PATH,
                    TDX_REF_PATH as _CFG_TDX_REF_PATH, CACHE_RATE_LIMIT)
from lib.data.cache import (CircuitBreaker, CircuitOpenError,
                            rate_limiter, _bucket_for)
from lib.data.broker import LRUCache
from lib.infra.utils import _safe_float
from lib.data.data_cache import get_financial_cache
from lib.data.data_source_registry import (
    _normalize_columns, _validate_dataframe, AllDataSourcesFailedError,
    _fetch_from_source, DATA_SOURCE_PRIORITY, _CIRCUIT_BREAKERS,
    get_stock_hist_multi_source,
    get_circuit_breaker_status,
)
from lib.data.news_signal import get_news_signals
from lib.data.market_utils import detect_market, normalize_code
# ADR-0039：资金流字段窗口契约（1 日值不得冒充 5 日）
from lib.data.data_protocol import (
    FLOW_WINDOW_1D, FLOW_WINDOW_5D, FUND_FLOW_MISSING_FIELDS,
    FUND_FLOW_SCHEMA_VERSION, normalize_fund_flow,
)

logger = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "cache"
CACHE_DIR.mkdir(exist_ok=True)

# ========== 路径配置 ==========
# P7-4：单一真相源归 config.py（默认值在此，env 覆盖在 import 时生效）
TDX_REF_PATH = Path(_CFG_TDX_REF_PATH)

# ========== 实时行情配置 ==========
# P2-config-migration-deferred
TDX_HQ_SERVERS = [
    ("119.147.212.81", 7709),
    ("112.74.214.43", 7709),
]

# (market, code) 列表 —— 0=沪, 1=深
REALTIME_SAMPLE_CODES = [
    (0, "600519"), (0, "601318"), (0, "600036"), (0, "600276"),
    (0, "601166"), (0, "600030"), (0, "601398"), (0, "600900"),
    (0, "601888"), (0, "600809"), (0, "601012"), (0, "600585"),
    (1, "000858"), (1, "000333"), (1, "002714"), (1, "000651"),
    (1, "000001"), (1, "002415"), (1, "300750"), (1, "002594"),
    (0, "601899"), (0, "600050"), (0, "601668"), (0, "600000"),
    (1, "000568"), (1, "002304"), (1, "300059"), (1, "002475"),
]

# ========== 缓存 TTL 配置（小时）==========
# P2-config-migration-deferred
CACHE_TTL = {
    "load_default": 2,          # _load_cache 默认 max_age_hours
    "clean_age_hours": 24,      # clean_cache 默认最大保留时间
    "clean_max_total_mb": 500,  # clean_cache 默认总大小上限
    "financial_default": 168,   # get_stock_financial 默认缓存（7天）
    "fund_flow": 1,             # get_stock_fund_flow 磁盘缓存（1小时）
}

# ========== 网络/数据窗口配置 ==========
# P2-config-migration-deferred
TDX_CONNECT_TIMEOUT_S = 5      # pytdx 行情服务器连接超时
NET_INFLOW_WINDOW_DAYS = 5     # 资金流向近 N 日窗口

# ========== API 限流 ==========
# 批次 B2-3 / P1-10：删掉这里的第二套 _RateLimiter 与第二个进程级实例。
# 根因是「限流器有两个真源」：cache.py 一个、本模块一个，各自 3 QPS 却
# 共用不了配额，且 10 线程并行取数被单条全局队列串行化。
# 现在全部走 lib.data.cache.rate_limiter（分桶）+ config.CACHE_RATE_LIMIT（唯一常量）。
RATE_LIMIT_CALLS_PER_SEC = CACHE_RATE_LIMIT  # 兼容旧引用，值由 config 单一真源给出
API_RETRY_MAX_ATTEMPTS = 3
API_RETRY_BASE_WAIT_S = 2.0


def _is_rate_limit_error(exc: Exception) -> bool:
    """检测异常是否由 API 限流引起

    限流特征: API 返 HTML 错误页 (rate-limit warning) 而非 JSON, 导致
    pd.DataFrame() 或 json.loads() 抛 JSONDecodeError,
    错误消息含 "Can not decode value starting with '<'" 或 "Expecting value"。

    区分限流 vs 真实错误: 限流需要更长 backoff (翻倍), 真实错误重试无意义。
    """
    if isinstance(exc, json.JSONDecodeError):
        return True
    msg = str(exc)
    return "Can not decode" in msg or "Expecting value" in msg


def _retry_api_call(func, *args, max_retries: int = API_RETRY_MAX_ATTEMPTS, **kwargs):
    """带重试和限流的 API 调用

    2026-06-09 增强: 区分 rate-limit 错误 (HTML/JSON decode 失败) vs 真实错误。
    - rate-limit: backoff 翻倍 (等待限流窗口过去)
    - 真实错误: 正常指数 backoff
    """
    last_error = None
    for attempt in range(max_retries):
        try:
            rate_limiter.acquire(_bucket_for(func))
            return func(*args, **kwargs)
        except Exception as e:
            last_error = e
            if attempt < max_retries - 1:
                # 限流错误 → 翻倍 backoff, 真实错误 → 正常 backoff
                if _is_rate_limit_error(e):
                    wait = API_RETRY_BASE_WAIT_S * (2 ** (attempt + 1))  # 翻倍
                    logger.info(f"API 限流 (尝试 {attempt + 1}/{max_retries}), {wait}s 后重试: {type(e).__name__}")
                else:
                    wait = API_RETRY_BASE_WAIT_S * (attempt + 1)
                    logger.debug(f"API 调用失败 (尝试 {attempt + 1}/{max_retries})，{wait}s 后重试: {e}")
                time.sleep(wait)
    raise last_error


# ========== 数据缓存 ==========

FIN_CACHE_DIR = CACHE_DIR / "fin"
FIN_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _cache_path(key: str) -> Path:
    """支持多层级子目录的缓存路径，如 fin/600519 或 hsj/sh/600000/180

    安全：禁止包含 .. 或绝对路径，防止路径遍历攻击
    """
    # 防止路径遍历：禁止 .. 或绝对路径分量
    if ".." in key or key.startswith("/") or key.startswith("~"):
        raise ValueError(f"Invalid cache key: {key}")
    if "/" in key:
        parts = key.split("/")
        subdir = parts[0]
        # 再次检查 subdir 不包含 ..
        if ".." in subdir or subdir.startswith("/"):
            raise ValueError(f"Invalid cache key subdir: {subdir}")
        (CACHE_DIR / subdir).mkdir(parents=True, exist_ok=True)
        return CACHE_DIR / (key.replace("/", "_") + ".parquet")
    return CACHE_DIR / f"{key}.parquet"


def _load_cache(key: str, max_age_hours: int = CACHE_TTL["load_default"]) -> pd.DataFrame:
    path = _cache_path(key)
    if not path.exists():
        return pd.DataFrame()
    mtime = datetime.fromtimestamp(path.stat().st_mtime)
    if datetime.now() - mtime > timedelta(hours=max_age_hours):
        path.unlink(missing_ok=True)
        return pd.DataFrame()
    try:
        return pd.read_parquet(path)
    except PermissionError as e:
        # P1-2 修复（2026-06-05）：权限错误不删文件（保留待人工诊断）
        logger.warning(f"[data_layer] 缓存文件权限错误 [{key}]: {e}，保留文件")
        return pd.DataFrame()
    except IsADirectoryError as e:
        # 路径是目录（不应该）
        logger.warning(f"[data_layer] 缓存路径是目录 [{key}]: {e}，保留路径")
        return pd.DataFrame()
    except (OSError, IOError) as e:
        # 其他 OSError（文件损坏：pyarrow 解码失败通常抛 OSError）
        logger.warning(f"[data_layer] 缓存文件损坏 [{key}]: {e}，删除并重试")
        path.unlink(missing_ok=True)
        return pd.DataFrame()
    except Exception as e:
        # P1-2 修复：未知错误（如 KeyError）不删文件
        # 可能是代码 bug 而非文件损坏，保留文件供诊断
        logger.warning(
            f"[data_layer] 缓存读取失败 [{key}] 但保留文件: {type(e).__name__}: {e}"
        )
        return pd.DataFrame()


def _save_cache(key: str, df: pd.DataFrame):
    if not df.empty:
        df.to_parquet(_cache_path(key), index=False)


def clean_cache(max_age_hours: int = CACHE_TTL["clean_age_hours"], max_total_mb: int = CACHE_TTL["clean_max_total_mb"]):
    """清理过期缓存 + LRU 淘汰"""
    if not CACHE_DIR.exists():
        return 0
    now = datetime.now()
    deleted = 0
    total_size = 0
    alive_files = []
    for path in CACHE_DIR.iterdir():
        if not path.is_file():
            continue
        if path.suffix not in (".parquet", ".json"):
            continue
        try:
            stat = path.stat()
            mtime = datetime.fromtimestamp(stat.st_mtime)
            # P1-1 修复（2026-06-07）：LRU 应按 atime 排序
            # Linux/macOS 默认 atime 在读文件时更新，Windows 也支持
            # 某些挂载点 (noatime) atime 不会更新 → 用 max(atime, mtime) 兜底
            atime = datetime.fromtimestamp(max(stat.st_atime, stat.st_mtime))
            size = stat.st_size
            age_hours = (now - mtime).total_seconds() / 3600
            if age_hours > max_age_hours:
                path.unlink(missing_ok=True)
                deleted += 1
            else:
                total_size += size
                alive_files.append((path, atime, size))
        except Exception as e:
            logger.debug(f"[data_layer] 缓存文件处理失败: {e}")
            continue
    max_bytes = max_total_mb * 1024 * 1024
    if total_size > max_bytes:
        # 按 atime（访问时间）升序排序，删最久未访问的
        alive_files.sort(key=lambda x: x[1])
        for path, _, size in alive_files:
            path.unlink(missing_ok=True)
            total_size -= size
            deleted += 1
            if total_size <= max_bytes:
                break
    if deleted > 0:
        logger.info(f"缓存清理: 删除 {deleted} 个文件")
    return deleted


# ========== 基本面数据获取 ==========

_financial_cache = get_financial_cache()  # 统一缓存实例

# 资金流向进程内缓存：扫描时 5 个策略 + ML 富集循环会对同一只股票重复调用
# get_stock_fund_flow，原函数无任何缓存，被全局 3/sec 限流放大成 5+ 分钟瓶颈。
# 这里做进程内字典缓存（单次扫描内去重）+ 磁盘缓存（跨扫描复用）。
_fundflow_cache: Dict[str, dict] = {}
_fundflow_cache_lock = threading.Lock()

# ADR-0016（2026-11-14）：资金流上游全局熔断器。
# 上游（东方财富/腾讯估算/akshare 兜底）全源失败连续达阈值后，短 TTL 内直接返回
# 零默认值，不再逐股烧重试退避——源拒连时单次未缓存调用实测 ~13.2s（重试
# 2s/4s backoff × 连接尝试），300 股批量场景按股票数放大即复现「5+ 分钟」级瓶颈。
# 语义边界：
# - 返回值形状与降级语义不变：熔断期间返回的零默认值与既有「所有源失败」路径一致，
#   不新增任何「假数据」；熔断只裁剪重复的失败尝试（成本），不改成功路径。
# - 失败信号 = _fetch_fund_flow 显式抛 FundFlowUnavailableError（全源异常）；
#   真实取到的零值（停牌/零流）正常返回、不计失败、不触发熔断。
# - 不写任何缓存（进程内/磁盘均不落「熔断标记」），避免把「上游不可达」持久化
#   成缓存内容（P-80 教训：测试基础设施都不该写生产缓存）。
# - 到期后半开：recovery_timeout 后下一次调用真实探测，成功即闭合、失败重开。
_FUND_FLOW_BREAKER = CircuitBreaker(failure_threshold=3, recovery_timeout=300)


class FundFlowUnavailableError(Exception):
    """资金流全部数据源获取失败（东财/腾讯估算 + akshare 兜底均异常）。"""


#: 显式缺失标记 —— 区别于「真实零值」（停牌/零流，main_net_ratio == 0 是有效数据）。
#: P0（2026-11-20）：缺失曾被伪装成全零 dict（main_net_ratio=0），实测会以
#: \u0060score_capital_flow(0, 0) == 1.0\u0060 的「假中性分」参与四维加权（L2 权重 35%），
#: 与真实中性(2.0)/真实强流出(0.0) 不可区分。本标记让缺失在数据层与评分层都显式。
# ADR-0039：缺失标记扩为四字段（含显式 flow_window），与真实零值区分。
FUND_FLOW_MISSING = dict(FUND_FLOW_MISSING_FIELDS)


# ADR-0018（2026-11-14）：资金流「市场批量」层——同花顺即时全市场（~5.2k 只，1 call ~12s）。
# 全局 3/sec 限流器是当初 5+ 分钟瓶颈的放大器：双缓存治了「重复取数」，但 4d 评分路径
# 的首次逐股取数仍要 300 股 × 3/sec 排队（≥100s）。市场批量 1 call 覆盖全市场，
# 把「逐股排队」变成「整场一次」。口径说明：batch 的 main_net_ratio = 净额/成交额
# （同花顺即时口径），与逐股东财「主力净占比」口径有差异——优先级上精确值（逐股
# 磁盘缓存）先于覆盖面（市场批量），即逐股东财值一旦有缓存就以它为准。
# 失败语义：batch 拉取异常/空 → 静默降级到逐股路径（熔断计数照旧，ADR-0016 不变）；
# batch 本身 1 call/hour，失败成本 ~12s，不设熔断。但需防「源挂时每股重拉」：
# 失败后进程内记短暂不可用标记（300s，不落盘——运行时状态，非数据，P-80 同源纪律），
# 期间直接跳过批量层走逐股路径。
_FUND_FLOW_MARKET_UNAVAILABLE_S = 300.0
_fundflow_market_unavailable_until = 0.0
_fundflow_market_lock = threading.Lock()


_CN_NUM_UNITS = {"亿": 1e8, "万": 1e4}


def _cn_number_to_float(v) -> float:
    """中文单位数字串 → float（"1.11亿"→1.11e8，"-9225.10万"→-9.22510e7）。

    P-121（2026-11-21）：同花顺净额/成交额列是**人读格式字符串**，pd.to_numeric
    会把它们整体 coerce 成 NaN——11-20 的「净额几乎全 NaN」由此伪装成上游失效
    （P-117 教训的变体：NaN 是我们自己制造的，不是上游缺数）。无法解析的值
    返回 NaN（真实缺失语义不变）。
    """
    if pd.isna(v):
        return float("nan")
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace(" ", "")
    if not s or s in ("-", "--"):
        return float("nan")
    try:
        for unit, mult in _CN_NUM_UNITS.items():
            if s.endswith(unit):
                return float(s[:-1]) * mult
        return float(s)
    except (ValueError, TypeError):
        return float("nan")


def _parse_market_fund_flow(df: pd.DataFrame) -> Dict[str, dict]:
    """解析同花顺全市场资金流帧 → {code: {"main_net_ratio", "net_inflow_5d"}}。

    与 _batch_fund_flow 的列兼容口径一致（「股票代码」/「净额」/「成交额」）；
    空帧 / 缺关键列返回空 dict（调用方降级）。

    P0（2026-11-20）：**不再把 NaN 填 0**。实测上游接口此刻返回 5216 行，
    但「净额」「成交额」等资金流列几乎全为 NaN（仅 4 条非零）—— 旧的
    fillna(0) 会产出 5209 条「假零值」冒充有效数据，评分层拿到
    main_net_ratio=0 → score_capital_flow 得 1.0 分（假中性）。
    净额全缺失的股票视为**该股资金流缺失**，不进结果，由调用方显式化。

    P-121（2026-11-21）修正：上述「几乎全 NaN」的主因是**中文单位数字串**
    （"1.11亿"/"-9225.10万"）被 to_numeric 整体 coerce 成 NaN——先用
    _cn_number_to_float 还原数值，之后仍解析不了的才按缺失处理。
    """
    if df is None or df.empty:
        return {}
    code_col = next((c for c in df.columns if "代码" in str(c)), None)
    if code_col is None:
        return {}
    net_col = next((c for c in df.columns if "净额" in str(c)), None)
    amount_col = next((c for c in df.columns if "成交额" in str(c)), None)
    if net_col is None:
        return {}
    cols = [code_col, net_col] + ([amount_col] if amount_col else [])
    work = df[cols].copy()
    work[code_col] = work[code_col].map(normalize_code)
    # ⚠ 不 fillna(0)：NaN = 上游没给数据（缺失），与真实 0 必须区分
    work[net_col] = work[net_col].map(_cn_number_to_float)
    if amount_col:
        work[amount_col] = work[amount_col].map(_cn_number_to_float)
    # 「该股有净额数据」标记：全 NaN 的组 pandas sum 会跳过得 0.0（又变假零值），
    # 必须用这个标记把它们摘出来。
    work["_has_net"] = work[net_col].notna().astype(int)
    agg: Dict[str, str] = {net_col: "sum", "_has_net": "max"}
    if amount_col:
        agg[amount_col] = "sum"
    grouped = work.groupby(code_col, as_index=False).agg(agg)

    nets = grouped[net_col].tolist()
    amts = (grouped[amount_col].tolist() if amount_col
            else [0.0] * len(grouped))
    out: Dict[str, dict] = {}
    for c, has, n, a in zip(grouped[code_col].tolist(),
                            grouped["_has_net"].tolist(), nets, amts):
        if not has:
            continue          # 净额全缺失 ⇒ 该股资金流缺失（不产出假零值）
        nf = 0.0 if pd.isna(n) else float(n)
        af = 0.0 if pd.isna(a) else float(a)
        # ADR-0039：同花顺「即时」是 1 日净额，禁止写入 net_inflow_5d。
        out[str(c)] = {
            "main_net_ratio": (nf / af) if af > 0 else 0,
            "net_inflow_1d": nf,
            "net_inflow_5d": None,
            "flow_window": FLOW_WINDOW_1D,
            "schema_version": FUND_FLOW_SCHEMA_VERSION,
        }
    return out


def _fetch_market_fund_flow() -> Dict[str, dict]:
    """拉取同花顺全市场即时资金流（1 call ~12s），解析失败返回空 dict（调用方降级）。"""
    try:
        df = _retry_api_call(ak.stock_fund_flow_individual, symbol="即时")
        return _parse_market_fund_flow(df)
    except Exception as e:
        logger.debug(f"[data_layer] 市场批量资金流拉取失败: {e}")
        return {}


def _get_market_fund_flow() -> Dict[str, dict]:
    """市场批量资金流（磁盘缓存 fundflow/_market，TTL 随 CACHE_TTL["fund_flow"]=1h）。

    进程内不单独缓存——调用方（get_stock_fund_flow / _batch_fund_flow）命中后各自
    填 _fundflow_cache；磁盘 double-check + 锁保证并发扫描只拉 1 次。
    拉取失败记进程内 300s 不可用标记（不落盘），期间直接返回空 dict 走逐股路径，
    防止源挂时每股重拉 12s（与 ADR-0016 熔断同哲学）。
    """
    disk = _load_cache("fundflow/_market", max_age_hours=CACHE_TTL.get("fund_flow", 1))
    if not disk.empty:
        cached_map = _market_df_to_map(disk)
        if cached_map:
            return cached_map
        # 存量脏缓存（全是假零值）⇒ 视为不可用，继续走重新拉取
        logger.warning("[data_layer] 资金流批量缓存无可用条目（全零脏表），重新拉取")
    with _fundflow_market_lock:
        global _fundflow_market_unavailable_until
        if time.time() < _fundflow_market_unavailable_until:
            return {}
        # double-check：等锁期间另一线程可能已完成拉取并落盘
        disk = _load_cache("fundflow/_market", max_age_hours=CACHE_TTL.get("fund_flow", 1))
        if not disk.empty:
            cached_map = _market_df_to_map(disk)
            if cached_map:
                return cached_map
        market = _fetch_market_fund_flow()
        if market:
            try:
                _save_cache("fundflow/_market", pd.DataFrame(
                    [{"code": c, **v} for c, v in market.items()]))
            except Exception:
                pass
        else:
            _fundflow_market_unavailable_until = time.time() + _FUND_FLOW_MARKET_UNAVAILABLE_S
            logger.warning(
                "[data_layer] 市场批量资金流拉取失败/为空，%.0f 秒内跳过批量层走逐股路径",
                _FUND_FLOW_MARKET_UNAVAILABLE_S,
            )
        return market


def _market_df_to_map(disk: pd.DataFrame) -> Dict[str, dict]:
    """磁盘缓存 → {6 位 code: {...}}；**跳过全零条目**。

    P0（2026-11-20）：存量脏缓存里是 5209 条「假零值」（上游 NaN 被 fillna(0)
    写下的），不得继续冒充有效数据。全零条目在此被剔除，交由逐股路径负责。
    """
    out: Dict[str, dict] = {}
    for _, r in disk.iterrows():
        row = r.to_dict()
        rec = normalize_fund_flow(row)
        ratio = rec.get("main_net_ratio")
        net_1d = rec.get("net_inflow_1d")
        ratio = 0.0 if ratio is None else float(ratio)
        net_1d = 0.0 if net_1d is None else float(net_1d)
        if not (ratio or net_1d):
            continue          # 全零 ⇒ 不可信（真实零流由逐股路径负责）
        out[normalize_code(r["code"])] = rec
    return out


def _to_float(v) -> Optional[float]:
    """将任意值转为 float，自动剥离千分位逗号和中文字符（亿/万）。

Returns:
    转换成功返回 float，失败或输入为 None 返回 None。"""
    return to_float(v, strip_grouping=True, strip_cn_units=True)


def _get_financial_data(code: str, as_of_date: Optional[str] = None,
                        live: bool = False) -> Optional[pd.Series]:
    """获取个股基本面数据（PE/PB/市值/质押率等）

    P2-2（2026-11-20）：新增 ``live=True`` 实时入口——实时扫描批量路径
    （strategies._batch_get_financial_data）此前调本函数不传 as_of_date，
    撞防前视 tripwire 恒 NotImplementedError → 被调用方吞掉 → **财务约束
    静默失效 6 个月**（评审 P2-2：报错文案指向的 get_stock_fundamentals_lite
    从未被实现）。live=True 声明「实时语义、数据取最新是正确行为」；
    backtest 守卫保持不变（默认 live=False + 无 as_of_date 仍 raise）。

    数据源优先级：
    1. FinancialCache（统一缓存，内存5min + 磁盘7天）
    2. 腾讯财经（PE/PB/市值）—— 直连，不依赖第三方
    3. akshare（PE/PB/市值）—— 备用
    4. 东方财富财报（毛利率/经营现金流/负债率/增长率）

    缓存：5分钟内存LRU + 7天 parquet 持久化（通过 FinancialCache 统一管理）

    §4.2 历史集成 TODO (2026-06-08, lib-incremental-audit §4.1):
    - 当前 4 数据源 (腾讯/akshare/东方财富/baostock) 都是实时拉取
    - backtest 走此路径 = 前视偏差 (Item 12 P0 #1 raise NotImplementedError 防误用)
    - 真正历史快照需 akshare/baostock 历史 API (multi-day 重构, ~1-2 周)
    - 集成完成后此函数可在 as_of_date != today 时自动走历史 API

    Args:

    Args:
        code: 股票代码（如 "600519"）
        as_of_date: 历史快照日期（YYYY-MM-DD）。**backtest 必须传入**
                   防止 look-ahead bias（拉取的是 T 日实时数据，但用作 T-1 日训练特征）

    P0 #1 修复 (2026-06-08, lib-incremental-audit §2.1):
    - 旧实现只 warning as_of_date 缺失, 实际仍拉 T 日实时数据
    - backtest 走此路径 = 前视偏差（P1-2 修复"待实现"未实现）
    - 修复: as_of_date 必传, 否则 raise NotImplementedError (强制 caller 传参)
    - 实时扫描路径 (scanner.py) 不传 as_of_date → caller 改用 get_stock_fundamentals_lite()
    - 真正历史快照实现需 akshare 历史接口, 本次仅"stamp"防止误用
    """
    if as_of_date is None and not live:
        # P0 #1 修复 (2026-06-08): 强制 raise 替代 warning
        # 旧 warning 被忽略导致 backtest 误用, 现在硬阻断
        # 实时扫描走 live=True（P2-2：报错文案指向的 get_stock_fundamentals_lite
        # 从未被实现——实时路径因此断了 6 个月）
        # backtest 必传 as_of_date='YYYY-MM-DD'
        raise NotImplementedError(
            f"_get_financial_data({code}) 必须传 as_of_date, "
            f"防止 backtest 前视偏差。实时扫描请显式传 live=True (走实时, 无 as_of_date)"
        )
    # 1. 缓存检查（优先复用 get_stock_fundamentals 的结果）
    cached = _financial_cache.get(code)
    if cached is not None:
        # 从统一 dict 格式转换为 _get_financial_data 约定的 pd.Series
        prof = cached.get("profitability") or {}
        solv = cached.get("solvency") or {}
        growth = cached.get("growth") or {}
        return pd.Series({
            "pe": None, "pb": None, "market_cap": None,
            "gross_margin": prof.get("gross_margin"),
            "revenue_growth": growth.get("revenue_growth"),
            "net_income_growth": growth.get("net_income_growth"),
            "operating_cash_flow": None,
            "_roe": prof.get("ROE"),
            "_debt_to_asset": solv.get("debt_to_asset"),
            "_source": cached.get("_source"),
        })

    # 2. 腾讯 PE/PB/市值（直连，不走缓存）
    data = pd.Series({
        "pe": None, "pb": None, "market_cap": None,
        "pledge_ratio": None, "net_assets": None,
        "revenue_growth": None, "prev_revenue_growth": None,
        "gross_margin": None, "operating_cash_flow": None,
    })

    try:
        from lib.data.data_ashare import get_tencent_pe_pb
        tencent = get_tencent_pe_pb(code)
        if tencent.get("pe"):
            data["pe"] = tencent["pe"]
        if tencent.get("pb"):
            data["pb"] = tencent["pb"]
        if tencent.get("market_cap"):
            data["market_cap"] = tencent["market_cap"]
    except Exception as e:
        logger.debug(f"[data_layer] 腾讯 PE/PB 获取失败 {code}: {e}")

    # 3. akshare 兜底（PE/PB/市值）
    try:
        info_df = _retry_api_call(ak.stock_individual_info_em, symbol=code)
        if info_df is not None and not info_df.empty and "item" in info_df.columns and "value" in info_df.columns:
            info = dict(zip(info_df["item"].astype(str), info_df["value"]))
            if data.get("pe") is None:
                data["pe"] = _to_float(info.get("市盈率-动态"))
            if data.get("pb") is None:
                data["pb"] = _to_float(info.get("市净率"))
            if data.get("market_cap") is None:
                data["market_cap"] = _to_float(info.get("总市值"))
    except Exception as e:
        logger.debug(f"[data_layer] akshare 基本面获取失败 {code}: {e}")

    # 4. 东方财富财报（毛利率 + 经营现金流 + 负债率 + 增长率）
    try:
        from lib.data.data_eastmoney_fin import get_em_financial
        em_data = get_em_financial(code)
        if em_data:
            if data.get("gross_margin") is None and em_data.get("gross_margin") is not None:
                data["gross_margin"] = em_data["gross_margin"]
            ocf = em_data.get("ocf_per_share")
            if ocf is not None:
                data["operating_cash_flow"] = ocf  # 每股经营现金流（元），用于 ocf_healthy 判断
            if em_data.get("revenue_growth") is not None:
                data["revenue_growth"] = em_data["revenue_growth"]
    except Exception as e:
        logger.debug(f"[data_layer] 东方财富财报获取失败 {code}: {e}")

    return data


# ========== 日线数据获取 ==========

def _fetch_from_tdx_local(code: str, days: int) -> pd.DataFrame:
    """从本地 TDX .day 文件读取日线（前复权优先，不复权兜底，取最新）

    前复权文件：sh/lday_4/, sz/lday_4/
    不复权文件：sh/lday/, sz/lday/

    当前复权数据过期时，自动 fallback 到不复权数据（取更新更晚的那个）。
    """
    try:
        from pytdx.reader import TdxDailyBarReader
    except ImportError:
        return pd.DataFrame()

    code = code.strip().zfill(6)
    # 用 helper 替代手写市场判断（修复 bj 静默丢失：旧代码 ("0","3","2","4","8") 把 4/8 开头都归 sz）
    market_str = detect_market(code)
    if market_str == "unknown":
        return pd.DataFrame()

    # 调用时重读 env（market_utils 同款约定，保测试 monkeypatch 语义）
    tdx_path = os.environ.get("TDX_DATA_PATH", _CFG_TDX_DATA_PATH)
    reader = TdxDailyBarReader()

    def _read_tdx_file(file_path: str) -> pd.DataFrame:
        """读取单个 .day 文件并标准化"""
        df = reader.get_df(file_path)
        if df.empty:
            return pd.DataFrame()
        df = df.reset_index()
        col_map = {"open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume"}
        df = df.rename(columns=col_map)
        for c in ["open", "high", "low", "close", "volume"]:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")
        return df[["date", "open", "high", "low", "close", "volume"]].copy()

    # 读取两个数据源
    qfq_path = Path(tdx_path) / market_str / "lday_4" / f"{market_str}{code}.day"
    hfq_path = Path(tdx_path) / market_str / "lday" / f"{market_str}{code}.day"

    df_qfq = pd.DataFrame()
    df_hfq = pd.DataFrame()

    if qfq_path.exists():
        try:
            df_qfq = _read_tdx_file(str(qfq_path))
        except Exception as e:
            logger.debug(f"[data_layer] TDX 前复权文件读取失败 [{code}]: {e}")

    if hfq_path.exists():
        try:
            df_hfq = _read_tdx_file(str(hfq_path))
        except Exception as e:
            logger.debug(f"[data_layer] TDX 不复权文件读取失败 [{code}]: {e}")

    # 选择更新更晚的数据源（前复权优先，但不复权更新更快时 fallback）
    if df_qfq.empty and df_hfq.empty:
        return pd.DataFrame()

    if df_qfq.empty:
        df = df_hfq
    elif df_hfq.empty:
        df = df_qfq
    else:
        qfq_date = df_qfq["date"].max()
        hfq_date = df_hfq["date"].max()
        # 前复权数据足够新（>= 不复权）时优先使用前复权
        if qfq_date >= hfq_date:
            df = df_qfq
        else:
            # 不复权数据更新，fallback
            logger.info(f"[data_layer] TDX 前复权过期 [{code}]: qfq={qfq_date} < hfq={hfq_date}，使用不复权数据")
            df = df_hfq

    if len(df) > days:
        df = df.tail(days)
    return df


def get_stock_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取个股日线（多源自动切换，带缓存）

    委托 data_source_registry.get_stock_hist_multi_source() 实现多源切换（ADR-0017，
    2026-11-14 本地 TDX 文件源摘到尾部）：
    baostock → tdx(公共服务器) → adata → westock → tushare → akshare
    → tdx_local_qfq → tdx_local
    每个数据源有独立熔断器，失败自动切换下一个。
    """
    cache_key = f"hist/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        # P2-4（2026-11-20，批次 C12）：命中侧轻量校验（列集完整性）——降级源写出的
        # 坏帧此前可钉满 24h TTL；不合规帧视为 miss 走重取（重取成功即覆盖写盘）
        missing = [c for c in ("date", "open", "high", "low", "close", "volume")
                   if c not in cached.columns]
        if not missing:
            return cached
        logger.warning(f"[cache] 缓存帧缺列 {missing}，视为 miss 重取: {cache_key}")

    try:
        df = get_stock_hist_multi_source(code, days=days, source="auto")
        if not df.empty:
            _save_cache(cache_key, df)
        return df
    except AllDataSourcesFailedError as e:
        logger.warning(f"get_stock_hist({code}) 所有数据源失败: {e}")
        return pd.DataFrame()
    except Exception as e:
        logger.debug(f"get_stock_hist({code}) 多源失败: {e}")
        return pd.DataFrame()


# 数据源熔断逻辑已移至 lib/data_source_registry.py（imports 已在文件顶部）


# ========== 指数/板块日线（本地 TDX 优先）==========

def _get_index_hist_online(code: str, days: int = 180) -> pd.DataFrame:
    """指数/板块日线在线实现（对外请用 get_index_hist）。

    Args:
        code: 指数代码，如 "000001"（上证）、"399001"（深证）、"880001"（板块）
        days: 获取天数
    """
    from lib.data.data_tdx import get_index_local
    cache_key = f"index/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    # 本地优先
    df = get_index_local(code, days)
    if not df.empty:
        _save_cache(cache_key, df)
        return df
    # 网络兜底 1：pytdx 行情服务器
    try:
        from lib.data.data_tdx import get_index_daily as _get_index_daily_net
        df = _get_index_daily_net(code, days)
        if not df.empty and "close" in df.columns:
            _save_cache(cache_key, df)
            return df
    except Exception as e:
        logger.debug(f"[data_layer] TDX 指数日线获取失败 [{code}]: {e}")

    # 网络兜底 2（ADR-0027）：腾讯/新浪指数网关。
    # 本地 TDX 与 pytdx 都不可达时，这是目前唯一稳的指数通道——baostock 已进
    # 黑名单（10001011），不能当兜底；指数代码歧义（000001 个股 vs 指数）由
    # data_kline_web.index_sym 显式处理，不复用个股 _sym。
    try:
        from lib.data.data_kline_web import get_index_kline_web
        df = get_index_kline_web(code, days)
        if not df.empty and "close" in df.columns:
            _save_cache(cache_key, df)
            return df
    except Exception as e:
        logger.debug(f"[data_layer] 网页网关指数日线获取失败 [{code}]: {e}")

    # 网络兜底 3：baostock（本地 TDX 目录与 pytdx 服务器都不可达时的历史兜底；
    # 2026-11-19 起该账号/ IP 被列入黑名单，保留但不作为主要依赖）
    try:
        from lib.data.data_baostock import get_index_kline
        df = get_index_kline(code, days)
        if not df.empty and "close" in df.columns:
            _save_cache(cache_key, df)
            return df
    except Exception as e:
        logger.debug(f"[data_layer] BaoStock 指数日线获取失败 [{code}]: {e}")
    return pd.DataFrame()


def get_index_hist(code: str, days: int = 180) -> pd.DataFrame:
    """指数日线：本地仓优先，在线取数成功后回填（ADR-0033）。

    指数没有复权概念，单一口径；离线模式只读本地仓，不发起请求。
    """
    from lib.data import local_store

    key = str(code).strip()
    if local_store.enabled():
        cached = local_store.read_frame("index", key)
        if not cached.empty and local_store.is_fresh("index", key):
            return cached.tail(days).reset_index(drop=True)
        if local_store.offline():
            return cached.tail(days).reset_index(drop=True) if not cached.empty else pd.DataFrame()

    df = _get_index_hist_online(code, days)
    if local_store.enabled() and not df.empty and "date" in df.columns:
        try:
            old = local_store.read_frame("index", key)
            merged = (pd.concat([old, df], ignore_index=True)
                      .drop_duplicates(subset=["date"], keep="last")
                      .sort_values("date")) if not old.empty else df
            local_store.write_frame("index", key, merged.tail(1500).reset_index(drop=True))
        except Exception as e:
            logger.warning(f"[local_store] 指数写回失败 {key}: {e}")
    return df


def get_ggt_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取港股通日线（本地文件）"""
    from lib.data.data_tdx import get_ggt_local
    cache_key = f"ggt/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = get_ggt_local(code, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


# ========== 沪股通日线（hsj）==========

def get_hsj_hist(code: str, market: str = "sh", days: int = 180) -> pd.DataFrame:
    """获取沪股通日线（本地文件）"""
    from lib.data.data_tdx import get_hsj_local
    cache_key = f"hsj/{market}/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = get_hsj_local(code, market, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


def get_option_hist(code: str, market: str = "sh", days: int = 180) -> pd.DataFrame:
    """获取期权日线（本地文件）"""
    from lib.data.data_tdx import _fetch_option_local
    cache_key = f"option/{market}/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = _fetch_option_local(code, market, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


def get_fund_hist(code: str, market: str = "open", days: int = 180) -> pd.DataFrame:
    """获取基金净值日线（本地文件）"""
    from lib.data.data_tdx import _fetch_fund_local
    cache_key = f"fund/{market}/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = _fetch_fund_local(code, market, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


def get_macro_hist_local(indicator: str = "CPI", days: int = 30) -> pd.DataFrame:
    """获取宏观指标历史（本地 TDX 文件）

    Args:
        indicator: 指标名，如 "CPI", "GDP", "SHIBOR_1W", "SLF7D"
        days: 最大记录数（宏观数据通常为月度/季度，优先返回最新数据）
    """
    from lib.data.data_tdx import _fetch_macro_local
    cache_key = f"macro/{indicator}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.macro_max_age_hours)
    if not cached.empty:
        return cached
    df = _fetch_macro_local(indicator, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


def get_bj_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取北交所日线（本地文件）"""
    from lib.data.data_tdx import get_bj_local
    cache_key = f"bj/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = get_bj_local(code, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


# ========== 新三板日线（xsb）==========

def get_xsb_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取新三板日线（本地文件）

    注意：新三板流动性较差，仅作数据完整性保留。

    Args:
        code: 股票代码（6位，如 "400001"）
        days: 获取天数
    """
    from lib.data.data_tdx import get_xsb_local
    cache_key = f"xsb/{code}/{days}"
    cached = _load_cache(cache_key, max_age_hours=get_config().cache.hist_max_age_hours)
    if not cached.empty:
        return cached
    df = get_xsb_local(code, days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


# ========== 实时行情 ==========

def get_realtime_quotes(force: bool = False) -> pd.DataFrame:
    """获取全市场实时行情（唯一实现委托：``lib/data/data_realtime.py``）。

    源顺序（ADR-0024，2026-11-18）：sina 全市场（ak.stock_zh_a_spot）→
    腾讯批量（qt.gtimg.cn，按上次成功代码表重建）→ pytdx 公共服务器样本股。
    盘中缓存 5 分钟、盘后 30 分钟；降级快照（< 4000 行或缺列）不写缓存。

    Args:
        force: True = 跳过缓存强制刷新。

    Returns:
        DataFrame，列名含 代码/名称/最新价/开盘价/最高价/最低价/成交量/成交额/涨跌幅。
        失败返回空 DataFrame（调用方须显式降级，不再静默返回样本帧当全市场）。

    历史沿革：
    - ADR-0017（2026-11-14）：akshare 升为主源，解决 pytdx 只返 ~28 只样本股的
      覆盖面问题；本地 TDX 源全部摘除。
    - ADR-0024（2026-11-18）：解析、单位归一（腾讯 手/万元 → 股/元）、降级校验
      收口到 data_realtime。本函数只保留「注入重试包装的主源」这一件事——
      不得再内置第二套解析或第二份缓存逻辑。
    """
    from lib.data import local_store
    from lib.data.data_realtime import get_market_snapshot

    if local_store.enabled() and local_store.offline():
        latest = _latest_snapshot()
        if not latest.empty:
            logger.warning(f"[local_store] 离线模式：使用本地快照 {latest.attrs.get('store_key')}")
        return latest

    df = get_market_snapshot(
        force=force,
        primary_fetch=lambda: _retry_api_call(ak.stock_zh_a_spot),
    )
    # 写回本地仓：只存完整快照（与 data_realtime 的降级判定同口径）
    if local_store.enabled() and not df.empty and len(df) >= 4000:
        key = _snapshot_key(df)
        try:
            local_store.write_frame("snapshot", key, df)
        except Exception as e:
            logger.warning(f"[local_store] 快照写回失败 {key}: {e}")
    return df


def _snapshot_key(df: pd.DataFrame) -> str:
    """快照按交易日归档：优先用时间戳列，退化到当天。"""
    try:
        if "时间戳" in df.columns:
            try:
                ts = pd.to_datetime(df["时间戳"], errors="coerce", format="mixed").max()
            except (ValueError, TypeError):
                ts = pd.to_datetime(df["时间戳"], errors="coerce").max()
            if pd.notna(ts):
                return ts.date().isoformat()
    except Exception:
        pass
    return datetime.now().date().isoformat()


def _latest_snapshot() -> pd.DataFrame:
    """离线模式读取最新一份本地快照（按文件名日期排序）。"""
    from lib.data import local_store
    folder = local_store.STORE_ROOT / "snapshot"
    if not folder.exists():
        return pd.DataFrame()
    files = sorted(folder.glob("*.parquet"))
    if not files:
        return pd.DataFrame()
    df = local_store.read_frame("snapshot", files[-1].stem)
    if not df.empty:
        df.attrs["store_key"] = files[-1].stem
    return df


def get_market_sentiment() -> Optional[float]:
    """获取市场情绪（涨跌比），失败时返回 None"""
    try:
        df = get_realtime_quotes()
        if df.empty:
            logger.warning("[data_layer] 实时行情为空，市场情绪未知")
            return None
        up_count = (df["涨跌幅"] > 0).sum()
        down_count = (df["涨跌幅"] < 0).sum()
        total = up_count + down_count
        if total == 0:
            logger.warning("[data_layer] 涨跌计数为0，市场情绪未知")
            return None
        ratio = (up_count - down_count) / total
        return max(-1, min(1, ratio))
    except Exception as e:
        logger.warning(f"[data_layer] 市场情绪获取失败: {e}")
        return None


# ========== 资金流向 ==========

def get_stock_fund_flow(code: str) -> dict:
    """获取资金流向数据（带进程内 + 磁盘缓存，跨策略去重）

    数据源优先级：
    1. 东方财富（优先）
    2. 腾讯成交量估算（次级）
    3. akshare（兜底）

    Returns:
        dict with keys: main_net_ratio, net_inflow_5d
        P0（2026-11-20）：**全源失败 / 熔断开启时显式抛 FundFlowUnavailableError**
        （不再返回全零默认值）。返回全零会让缺失以「假中性 1.0 分」进入四维加权，
        与真实中性/强流出不可区分。真实零值（停牌/零流）仍正常返回零 dict。

    性能说明：扫描时 5 个策略 + ML 富集循环会对同一只股票重复调用本函数，
    而原函数无任何缓存，导致被全局 3/sec 限流放大成 5+ 分钟瓶颈。
    这里加进程内字典缓存（单次扫描内去重）+ 磁盘缓存（跨扫描复用）。

    熔断说明（ADR-0016，2026-11-14）：上游连续 3 次全源失败后熔断 300s，
    期间直接返回零默认值——源拒连时单次未缓存调用实测 ~13.2s（重试 backoff），
    300 股批量场景按股票数放大即复现「5+ 分钟」级瓶颈，熔断把它压到约
    3 次尝试的成本。真实零值（停牌/零流）与全源失败由异常路径区分，
    前者不计失败、不触发熔断。
    """
    # 入口归一：全链路统一 6 位（P0 2026-11-20）——调用方可能给 int / 'sz000858'
    code = normalize_code(code)

    # 0) 项目内本地数据仓（ADR-0033）：离线只读；在线且新鲜则直接复用
    from lib.data import local_store
    if local_store.enabled():
        stored = local_store.read_json("fundflow", code)
        if stored is not None and (local_store.offline() or local_store.is_fresh("fundflow", code)):
            return stored
        if local_store.offline():
            # N8（2026-11-22，增量评审）：离线缺失不再返回全零假中性——对齐 P-114
            # 「不再用全零冒充」（0 值会以 1.0 分假中性进入四维加权，与真实中性
            # 不可区分）。消费端 strategies.py:274 已显式捕获本异常（资金流维剔除）。
            raise FundFlowUnavailableError(
                f"fund_flow offline: 本地仓缺失 {code}（QUANT_OFFLINE=1 且无缓存）")

    # 1) 进程内缓存（同进程内重复调用直接命中，O(1)）
    with _fundflow_cache_lock:
        cached = _fundflow_cache.get(code)
    if cached is not None:
        return cached
    # 2) 磁盘缓存（跨进程/跨扫描复用，限流更友好）
    try:
        disk = _load_cache(f"fundflow/{code}", max_age_hours=CACHE_TTL.get("fund_flow", 1))
        if not disk.empty:
            # ADR-0039：磁盘缓存按 schema 归一；v1 旧值的「5d」视为 1 日
            res = normalize_fund_flow(disk.iloc[0].to_dict())
            with _fundflow_cache_lock:
                _fundflow_cache[code] = res
            return res
    except Exception:
        pass

    # 2.5) 市场批量层（ADR-0018）：同花顺全市场即时 1 call/小时。命中即返回并填进程
    #      缓存；未命中（停牌/新股不在榜）或批量失败 → 继续逐股路径。覆盖面优先级
    #      在逐股精确值（上一层磁盘缓存）之后。
    market = _get_market_fund_flow()
    if code in market:
        res = market[code]
        with _fundflow_cache_lock:
            _fundflow_cache[code] = res
        return res

    result = None
    # 3) 全局熔断（ADR-0016）：开启期间直接走零默认值（与「所有源失败」降级一致），
    #    不再逐股重试；到期后半开探测一次，成功闭合、失败重开。
    try:
        result = _FUND_FLOW_BREAKER.call(_fetch_fund_flow, code)
    except CircuitOpenError as e:
        # P0（2026-11-20）：熔断 = 上游不可用 ⇒ 数据缺失，显式抛错而非返回全零。
        # 性能语义不变（熔断开启后不再 fetch），仅失败表达从「假中性」改为「显式缺失」。
        logger.debug(f"[data_layer] 资金流熔断中，数据不可用 {code}")
        raise FundFlowUnavailableError(
            f"fund_flow circuit open for {code} (upstream unavailable)"
        ) from e
    except FundFlowUnavailableError:
        # P0（2026-11-20）：全源失败 = 数据缺失，显式抛错（不再静默返回全零）。
        # 「真实零值」在 _fetch_fund_flow 内正常返回，不走本分支 —— 两者由此区分。
        logger.debug(f"[data_layer] 资金流全源失败 {code}：数据不可用")
        raise

    # 仅缓存成功取数（含 legitimately 为零的股票），不缓存「全部源失败」的默认值，
    # 以免掩盖瞬时故障、阻断后续重试。
    if result.get("main_net_ratio", 0) != 0 or result.get("net_inflow_5d", 0) != 0:
        with _fundflow_cache_lock:
            _fundflow_cache[code] = result
        # Δ4（2026-11-22）：落仓失败（跨进程锁竞争/磁盘满）不得污染本次成功取数
        # ——旧实现裸抛会被策略层计为策略失败（failure_tracker 误伤放大），而
        # 进程缓存 :1057 已先行命中兜底，同进程重取不再走这里。
        try:
            local_store.write_json("fundflow", code, result)
        except Exception as e:
            logger.warning(f"[data_layer] fundflow 落仓失败 {code}: {e}")
        try:
            _save_cache(f"fundflow/{code}", pd.DataFrame([result]))
        except Exception:
            pass
    return result


def _fetch_fund_flow(code: str) -> dict:
    """实际拉取资金流向（不含缓存），见 get_stock_fund_flow。"""
    # 1. 东方财富 + 腾讯估算（统一入口）
    try:
        from lib.data.data_fund_flow import get_fund_flow_simple
        result = get_fund_flow_simple(code)
        # 只要有有效数据就返回
        if result.get("main_net_ratio", 0) != 0 or result.get("net_inflow_5d", 0) != 0:
            return result
    except Exception as e:
        logger.debug(f"[data_layer] 资金流向获取失败 {code}: {e}")

    # 2. akshare 兜底
    try:
        market = detect_market(code) if detect_market(code) in ("sh", "sz") else "sz"
        df = _retry_api_call(ak.stock_individual_fund_flow, stock=code, market=market)
        if not df.empty:
            latest = df.iloc[-1]
            main_net_ratio = 0.0
            for col in df.columns:
                if "主力净流入-净占比" in str(col):
                    main_net_ratio = _safe_float(latest[col]) / 100.0
                    break
            net_inflow_5d = None
            net_inflow_1d = None
            recent = df.tail(NET_INFLOW_WINDOW_DAYS)
            for col in df.columns:
                if "主力净流入-净额" in str(col):
                    vals = pd.to_numeric(recent[col], errors="coerce").dropna()
                    # ADR-0039：不足 5 根有效 K 线 → 真 5d 缺失，不拿短窗冒充。
                    if len(vals) >= NET_INFLOW_WINDOW_DAYS:
                        net_inflow_5d = float(vals.sum())
                    net_inflow_1d = _safe_float(latest[col])
                    break
            return {
                "main_net_ratio": main_net_ratio,
                "net_inflow_5d": net_inflow_5d,
                "net_inflow_1d": net_inflow_1d,
                "flow_window": FLOW_WINDOW_5D if net_inflow_5d is not None else (
                    FLOW_WINDOW_1D if net_inflow_1d is not None else None),
                "schema_version": FUND_FLOW_SCHEMA_VERSION,
            }
    except Exception as e:
        logger.debug(f"[data_layer] akshare 资金流向失败 {code}: {e}")

    # ADR-0016：全源失败显式抛错（供熔断器计数），不再静默返回全零——
    # 真实取到的零值（停牌/零流）在上方正常返回，两者由此区分。
    raise FundFlowUnavailableError(
        f"fund_flow all sources failed for {code} (eastmoney/tencent + akshare)"
    )


def _batch_fund_flow(codes: list) -> dict:
    """批量获取资金流向（ADR-0018：走市场批量缓存，与 get_stock_fund_flow 共享同一次拉取）。

    Args:
        codes: 股票代码列表（6 位字符串）。

    Returns:
        {code: {"main_net_ratio": float, "net_inflow_5d": float}, ...}
        key 统一为 6 位代码。批量未命中时逐股回退；仍取不到 ⇒ 该 code 的值为
        \u0060FUND_FLOW_MISSING\u0060（main_net_ratio 为 None），**不再用全零冒充**。
    """
    result = {}
    market = _get_market_fund_flow()
    for raw_code in codes:
        code = normalize_code(raw_code)
        # 批量层命中（口径统一 6 位后，0 开头代码不再 MISSING）
        if code in market:
            result[code] = market[code]
            continue
        # 批量未命中（停牌/新股/不在榜）→ 逐股回退；仍失败即显式缺失（不伪装全零）
        try:
            result[code] = get_stock_fund_flow(code)
        except FundFlowUnavailableError:
            result[code] = dict(FUND_FLOW_MISSING)
    return result


def _batch_get_news_signals(codes: List[str]) -> Dict[str, dict]:
    """批量并行获取新闻/事件信号（解决 N+1 查询问题）

    Args:
        codes: 股票代码列表

    Returns:
        Dict[code -> signals dict]，每个 dict 包含 major_positive/earnings_positive/institutional_buy/no_negative
    """
    from lib.data.news_signal import get_news_signals as _get_news_signals
    results = {}
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {
            executor.submit(_get_news_signals, code): code
            for code in codes
        }
        for future in as_completed(futures):
            code = futures[future]
            try:
                results[code] = future.result()
            except Exception as e:
                logger.debug(f"[data_layer] 新闻信号获取失败 [{code}]: {e}")
                results[code] = {
                    "major_positive": False,
                    "earnings_positive": False,
                    "institutional_buy": False,
                    "no_negative": True,
                }
    return results


# 新闻/业绩信号已移至 lib/signal_fetcher.py（imports 已在文件顶部）


# ========== 专项数据获取（期权/债券/宏观） ==========

def get_options_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取期权日线历史（通过 pytdx）"""
    try:
        from lib.data.data_options import get_options_daily
        return get_options_daily(code, days=days)
    except Exception as e:
        logger.debug(f"获取期权 {code} 失败: {e}")
        return pd.DataFrame()


def get_cb_hist(code: str, days: int = 180) -> pd.DataFrame:
    """获取可转债历史行情"""
    try:
        from lib.data.data_bond import get_cb_history
        return get_cb_history(code)
    except Exception as e:
        logger.debug(f"获取可转债 {code} 失败: {e}")
        return pd.DataFrame()


def get_repo_hist(code: str = "204001", days: int = 30) -> pd.DataFrame:
    """获取交易所回购历史"""
    try:
        from lib.data.data_bond import get_repo_history
        return get_repo_history(code=code, days=days)
    except Exception as e:
        logger.debug(f"获取回购 {code} 失败: {e}")
        return pd.DataFrame()


def get_macro_hist(indicator: str = "shibor", days: int = 30) -> pd.DataFrame:
    """获取宏观指标历史

    Args:
        indicator: shibor | lpr | yield | gold | oil | panel
        days: 天数
    """
    try:
        from lib.data.data_macro import (
            get_shibor, get_lpr, get_china_yield,
            get_gold, get_crude_oil, get_macro_panel,
        )
    except ImportError:
        return pd.DataFrame()

    try:
        if indicator == "shibor":
            return get_shibor(days=days)
        elif indicator == "lpr":
            return get_lpr(days=days)
        elif indicator == "yield":
            return get_china_yield(days=days)
        elif indicator == "gold":
            return get_gold(days=days)
        elif indicator == "oil":
            return get_crude_oil(days=days)
        elif indicator == "panel" or indicator == "all":
            return get_macro_panel(days=days)
        else:
            logger.warning(f"未知宏观指标: {indicator}")
            return pd.DataFrame()
    except Exception as e:
        logger.debug(f"获取宏观指标 {indicator} 失败: {e}")
        return pd.DataFrame()


# ========== 市场统计数据（ScJyData_zbca）==========

def get_market_stats(days: int = 30) -> pd.DataFrame:
    """获取市场统计面板（ScJyData_zbca）

    包含：期货持仓(IH5/IF6/IC7)、担保品(DBZJ)、龙虎榜(LHB)、涨跌停(ZT)等指标
    """
    from lib.data.data_scjy import get_market_stats as _get
    cache_key = f"scjy/market_stats/{days}"
    cached = _load_cache(cache_key, max_age_hours=24)
    if not cached.empty:
        return cached
    df = _get(days)
    if not df.empty:
        _save_cache(cache_key, df)
    return df


def get_latest_market_stats() -> dict:
    """获取最新市场统计（dict 格式）"""
    from lib.data.data_scjy import get_latest_stats as _get_latest
    cache_key = "scjy/latest"
    cached = _load_cache(cache_key, max_age_hours=24)
    if not cached.empty:
        return {col: cached.iloc[0][col] for col in cached.columns}
    result = _get_latest()
    if result:
        # 缓存 dict 格式（转单行 DataFrame）
        _save_cache(cache_key, pd.DataFrame([result]))
    return result


# ========== 高频Tick数据（tdxgp）==========

def get_gp_data(code: str, market: str = "sz",
                record_types: list = None) -> pd.DataFrame:
    """获取高频Tick数据

    Args:
        code: 股票代码（6位，如 "000001"）
        market: 市场 sh/sz/bj
        record_types: 可选，只解析指定类型（如 [1, 47]）
                     1 = 年报/季报财务（0x01）
                     47 = 最近日线（0x2F）
                     3 = 日线指标A（0x03）
    """
    from lib.data.data_tdx_gp import get_gp_data as _get_gp
    return _get_gp(code, market, record_types=record_types)


# ========== 财务报表（cw/gpcw）==========

def get_stock_financial(code: str) -> pd.DataFrame:
    """获取股票财务数据

    数据来源：TDX 本地 gpcw*.dat 财务报表
    返回：field_index, value_main, value_aux, raw_bytes

    注意：字段含义（收入/利润/EPS等）尚未完全解码。
    具体含义参考 lib/data_tdx_fin.py 头部注释。
    """
    from lib.data.data_tdx_fin import GpcwReader, tdx_fin_available
    cache_key = f"fin/cw/{code}"
    cached = _load_cache(cache_key, max_age_hours=CACHE_TTL["financial_default"])  # 财务报表季度更新，缓存7天
    if not cached.empty:
        return cached
    # P-104：TDX 财务目录不存在时直接返回空帧——factors.get_financial_valuation_factor
    # 每只候选股都会走这里，旧实现对每只都打一条 "找不到 gpcw" 告警。
    if not tdx_fin_available():
        return pd.DataFrame()

    reader = GpcwReader()
    df = reader.read_stock(code)
    if not df.empty:
        _save_cache(cache_key, df)
    return df

def get_financial_codes() -> list:
    """获取所有有财务数据的股票代码"""
    from lib.data.data_tdx_fin import GpcwReader, tdx_fin_available
    if not tdx_fin_available():
        return []
    reader = GpcwReader()
    return reader.read_all_codes()

def get_financial_file_info() -> dict:
    """获取当前财务数据文件信息"""
    from lib.data.data_tdx_fin import GpcwReader
    reader = GpcwReader()
    return reader.get_file_info()


# ========== 板块映射（infoharbor_block）==========

_block_cache = None
_stock_to_blocks_cache = None


def _load_block_mapping():
    """加载 infoharbor_block.dat 板块映射"""
    global _block_cache, _stock_to_blocks_cache
    if _block_cache is not None:
        return

    from pathlib import Path
    block_file = TDX_REF_PATH / "infoharbor_block.dat"
    if not block_file.exists():
        _block_cache = {}
        _stock_to_blocks_cache = {}
        return

    blocks = {}
    stock_to_blocks = {}
    current_block = None

    with open(block_file, "r", encoding="gbk", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("#"):
                parts = line.split(",")
                current_block = parts[0][1:]  # remove #
                blocks[current_block] = []
            elif current_block and line:
                for item in line.split(","):
                    item = item.strip()
                    if "#" in item:
                        code = item.split("#")[1]
                        blocks[current_block].append(code)
                        if code not in stock_to_blocks:
                            stock_to_blocks[code] = []
                        stock_to_blocks[code].append(current_block)

    _block_cache = blocks
    _stock_to_blocks_cache = stock_to_blocks


def get_stock_blocks(code: str) -> List[str]:
    """获取股票所属板块列表（本地仓优先，ADR-0033；TDX 文件为兼容回退）。

    blocks 仓在 data/store/blocks/{code}.json，由 scripts/data_sync.py --datasets blocks 落地。
    TDX 目录删除后 infoharbor_block.dat 为空，本地仓成为板块归属主来源。
    """
    from lib.data import local_store
    if local_store.enabled():
        stored = local_store.read_json("blocks", code)
        if stored is not None and (local_store.offline() or local_store.is_fresh("blocks", code)):
            return stored if isinstance(stored, list) else []
    _load_block_mapping()
    return _stock_to_blocks_cache.get(code, [])


def get_block_stocks(block_name: str) -> List[str]:
    """获取板块内所有股票代码"""
    _load_block_mapping()
    return _block_cache.get(block_name, [])


def get_all_blocks() -> Dict[str, List[str]]:
    """获取所有板块映射"""
    _load_block_mapping()
    return _block_cache


# ========== PE/PB/市值数据（tdxstat.cfg）==========

_tdxstat_cache = None


def _load_tdxstat():
    """加载 tdxstat.cfg + tdxstat2.cfg PE/PB/市值数据"""
    global _tdxstat_cache
    if _tdxstat_cache is not None:
        return

    from pathlib import Path
    stats = {}

    # tdxstat.cfg: [0]=market [1]=code [2]=div_yield [3]=PE [9]=PE_ttm [10]=PB [11]=total_mv
    # 市值单位：raw/100=亿元；股息率：raw/10=元/股
    stat_file = TDX_REF_PATH / "tdxstat.cfg"
    if stat_file.exists():
        with open(stat_file, "r", encoding="gbk", errors="replace") as f:
            for line in f:
                fields = line.strip().split("|")
                if len(fields) < 12:
                    continue
                code = fields[1]
                try:
                    pe = float(fields[3]) if fields[3] else None
                    pb = float(fields[10]) if fields[10] else None
                    div_yield = float(fields[2]) / 10 if fields[2] else None  # raw/10=元/股
                except (ValueError, IndexError):
                    pe = pb = div_yield = None
                stats[code] = {"pe": pe, "pb": pb, "div_yield": div_yield}

    # tdxstat2.cfg: [0]=market [1]=code [2]=date [3]=total_mv [5]=circ_mv
    # 市值单位：raw/100=亿元
    stat2_file = TDX_REF_PATH / "tdxstat2.cfg"
    if stat2_file.exists():
        with open(stat2_file, "r", encoding="gbk", errors="replace") as f:
            for line in f:
                fields = line.strip().split("|")
                if len(fields) < 6:
                    continue
                code = fields[1]
                try:
                    total_mv = float(fields[3]) / 100 if fields[3] else None  # raw/100=亿元
                    circ_mv = float(fields[5]) / 100 if fields[5] else None
                except (ValueError, IndexError):
                    total_mv = circ_mv = None
                if code in stats:
                    stats[code]["total_mv"] = total_mv
                    stats[code]["circ_mv"] = circ_mv
                else:
                    stats[code] = {"total_mv": total_mv, "circ_mv": circ_mv}

    _tdxstat_cache = stats


def get_stock_valuation(code: str) -> Dict:
    """获取股票估值数据（PE/PB/市值）"""
    _load_tdxstat()
    return _tdxstat_cache.get(code, {})


# ========== 基金持仓数据（fundstk.dat）==========

_fundstk_cache = None


def _load_fundstk():
    """加载 fundstk.dat 基金持仓明细"""
    global _fundstk_cache
    if _fundstk_cache is not None:
        return

    from pathlib import Path
    stk_file = TDX_REF_PATH / "fundstk.dat"
    if not stk_file.exists():
        _fundstk_cache = {}
        return

    holdings = {}  # code -> {fund_count, total_weight, total_value, date}
    with open(stk_file, "r", encoding="gbk", errors="replace") as f:
        for line in f:
            parts = line.strip().split("|")
            if len(parts) < 4:
                continue
            code = parts[0]
            date = parts[1]
            fund_count = 0
            total_weight = 0.0
            total_value = 0.0
            for p in parts[3:]:
                if not p.strip():
                    continue
                fields = p.split(",")
                if len(fields) >= 7:
                    fund_count += 1
                    try:
                        total_value += float(fields[4]) if fields[4] else 0
                        total_weight += float(fields[6]) if fields[6] else 0
                    except ValueError:
                        pass
            if fund_count > 0:
                holdings[code] = {
                    "fund_count": fund_count,
                    "total_weight": round(total_weight, 2),
                    "total_value": round(total_value, 2),
                    "date": date,
                }

    _fundstk_cache = holdings


def get_fund_holdings(code: str) -> Dict:
    """获取股票的基金持仓数据"""
    _load_fundstk()
    return _fundstk_cache.get(code, {})


def get_fund_holdings_all() -> Dict[str, Dict]:
    """获取所有股票的基金持仓数据"""
    _load_fundstk()
    return _fundstk_cache


# ========== 除权除息数据（gbbq，pytdx 解密）==========

_gbbq_cache = None


def _load_gbbq():
    """加载 gbbq 除权除息数据（使用 pytdx GbbqReader 解密）"""
    global _gbbq_cache
    if _gbbq_cache is not None:
        return

    from pathlib import Path
    gbbq_file = TDX_REF_PATH / "gbbq"
    if not gbbq_file.exists():
        _gbbq_cache = {}
        return

    try:
        from pytdx.reader import GbbqReader
        reader = GbbqReader()
        df = reader.get_df(str(gbbq_file))
        # Group by (market, code) → sorted list of events
        _gbbq_cache = {}
        for _, row in df.iterrows():
            code = row["code"]
            if code not in _gbbq_cache:
                _gbbq_cache[code] = []
            _gbbq_cache[code].append({
                "date": int(row["datetime"]),
                "category": int(row["category"]),
                "hongli": float(row["hongli_panqianliutong"]),
                "peigujia": float(row["peigujia_qianzongguben"]),
                "songzhuangu": float(row["songgu_qianzongguben"]),
                "peigu_hou": float(row["peigu_houzongguben"]),
            })
        # Sort each stock's events by date
        for code in _gbbq_cache:
            _gbbq_cache[code].sort(key=lambda x: x["date"])
    except Exception as e:
        logging.getLogger(__name__).warning(f"gbbq 加载失败: {e}")
        _gbbq_cache = {}


def get_exright_events(code: str, start_date: int = 0) -> List[Dict]:
    """获取股票的除权除息事件列表

    Args:
        code: 股票代码（如 "600519"）
        start_date: 起始日期（如 20200101），0 表示全部

    Returns:
        list of dicts with keys: date, category, hongli, songzhuangu, etc.
    """
    _load_gbbq()
    events = _gbbq_cache.get(code, [])
    if start_date > 0:
        events = [e for e in events if e["date"] >= start_date]
    return events


def get_dividend_amount(code: str, year: int = 0) -> float:
    """获取股票的年度每股分红总额

    Args:
        code: 股票代码
        year: 年份（如 2025），0 表示最近一年

    Returns:
        每股分红总额（元）
    """
    _load_gbbq()
    events = _gbbq_cache.get(code, [])
    if year > 0:
        events = [e for e in events if e["date"] // 10000 == year and e["category"] == 1]
    else:
        events = [e for e in events if e["category"] == 1]
        if events:
            latest_year = max(e["date"] for e in events) // 10000
            events = [e for e in events if e["date"] // 10000 == latest_year]
    return sum(e["hongli"] for e in events) / 10  # raw/10=元/股
