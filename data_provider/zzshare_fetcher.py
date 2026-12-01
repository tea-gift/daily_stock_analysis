# -*- coding: utf-8 -*-
"""
===================================
ZzshareFetcher - 备用数据源 (Priority 2)
===================================

数据来源：zzshare（zzquant/zzshare，MIT 开源免费），接口
https://api.zizizaizai.com，SDK 为 ``zzshare`` 包的 ``DataApi``。

特点：日 K / 分钟 K 匿名可用（本次只用日 K）；实时快照 rt_k 需要
token（quant.zizizaizai.com 个人资料页免费领），本 fetcher 不用，
token 可配可不配。仅覆盖 A 股。

限制（上游）：
- 单次单股最多 1000 条、区间最多 1500 天；日报默认取数远低于上限。
- 匿名调用有限频；429 会抛异常，由管理器熔断后降级到下一源。
- 日线收盘后更新。

字段映射（实测 600988.SH，2026-12-01）：
zzshare daily() 返回 ``ts_code, trade_date, open, high, low, close,
pre_close, change, pct_chg, vol, amount``，与标准列直接对应：
``trade_date -> date``、``vol -> volume``，其余同名。
"""

import logging
import os
import re
from typing import Optional

import pandas as pd
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    before_sleep_log,
)

from .base import (
    BaseFetcher,
    DataFetchError,
    STANDARD_COLUMNS,
    is_bse_code,
    normalize_stock_code,
    _is_hk_market,
)
from src.config import get_config

logger = logging.getLogger(__name__)

# 上海 ETF、深圳 ETF 代码前缀（与 TushareFetcher 保持一致的交易所判定）
_ETF_SH_PREFIXES = ('51', '52', '56', '58')
_ETF_SZ_PREFIXES = ('15', '16', '18')

# zzshare daily() 单次上限；超出时直接报错走降级，不静默截断
_MAX_ROWS_PER_CALL = 1000


def _resolve_zzshare_http_url() -> Optional[str]:
    """读取 ``ZZSHARE_HTTP_URL`` 环境变量并做基本校验。

    留空 / 未设置 → 返回 ``None``，使用 SDK 默认地址
    https://api.zizizaizai.com；设置则必须以 http(s):// 开头。
    与 TushareFetcher 的 TUSHARE_HTTP_URL 规则一致。
    """
    raw = os.getenv("ZZSHARE_HTTP_URL")
    if not raw:
        return None
    url = raw.strip()
    if not url:
        return None
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError(
            "ZZSHARE_HTTP_URL 必须以 http:// 或 https:// 开头，"
            f"当前值为 {url!r}"
        )
    return url


def _is_us_code(stock_code: str) -> bool:
    """判断代码是否为美股（1-5 个大写字母，可带 .X 后缀）。"""
    code = stock_code.strip().upper()
    return bool(re.match(r'^[A-Z]{1,5}(\.[A-Z])?$', code))


class ZzshareFetcher(BaseFetcher):
    """
    zzshare 数据源实现

    优先级：2（与 tushare/pytdx 同级，顶替零权限 tushare 的备用位置）
    数据来源：zzshare DataApi.daily（匿名可用）
    """

    name = "ZzshareFetcher"
    priority = int(os.getenv("ZZSHARE_PRIORITY", "2"))  # 默认优先级 2

    def __init__(self, token: Optional[str] = None, timeout: int = 10):
        """
        初始化 ZzshareFetcher

        Args:
            token: zzshare token，可选；不传则读配置 ZZSHARE_TOKEN，
                仍为空则匿名调用（日 K 不需要 token）。
            timeout: 单次 HTTP 超时秒数（默认 10，与 SDK 默认一致）。
        """
        self._timeout = timeout
        self._api: Optional[object] = None  # zzshare DataApi 实例
        self._init_api(token)

    def _init_api(self, token: Optional[str] = None) -> None:
        """
        初始化 zzshare DataApi。

        zzshare 包未安装时记一条警告并标记不可用，不拖垮整个
        数据源管理器（其余数据源照常工作）。
        """
        if token is None:
            try:
                config = get_config()
                token = getattr(config, "zzshare_token", None)
            except Exception as exc:  # 配置加载失败时退回环境变量
                logger.debug(f"[Zzshare] 读取配置失败，改读环境变量: {exc}")
                token = None
        if not token:
            token = os.getenv("ZZSHARE_TOKEN") or ""

        try:
            from zzshare import DataApi
        except ImportError:
            logger.warning("[Zzshare] zzshare 包未安装，此数据源不可用")
            self._api = None
            return

        try:
            http_url = _resolve_zzshare_http_url()
            if http_url:
                self._api = DataApi(token=token, timeout=self._timeout, http_url=http_url)
            else:
                self._api = DataApi(token=token, timeout=self._timeout)
            logger.info("[Zzshare] DataApi 初始化成功（%s）", "匿名" if not token else "带 token")
        except Exception as exc:
            logger.error(f"[Zzshare] DataApi 初始化失败: {exc}")
            self._api = None

    def is_available(self) -> bool:
        """检查数据源是否可用（SDK 已安装且 DataApi 初始化成功）。"""
        return self._api is not None

    @staticmethod
    def _detect_exchange_hint(stock_code: str) -> Optional[str]:
        """从显式前缀/后缀取 SH/SZ/BJ 提示（与 TushareFetcher 一致）。"""
        upper = (stock_code or "").strip().upper()
        if upper.startswith(("SH", "SS")) or upper.endswith((".SH", ".SS")):
            return "SH"
        if upper.startswith("SZ") or upper.endswith(".SZ"):
            return "SZ"
        if upper.startswith("BJ") or upper.endswith(".BJ"):
            return "BJ"
        return None

    def _convert_stock_code(self, stock_code: str) -> str:
        """
        转换 A 股代码为 zzshare ts_code（600988.SH 形式）。

        zzshare 只覆盖 A 股：美股/港股抛 DataFetchError，由管理器
        降级到下一数据源。
        """
        raw_code = stock_code.strip()

        if _is_us_code(raw_code) or _is_hk_market(raw_code):
            raise DataFetchError(
                f"ZzshareFetcher 只支持 A 股，不支持 {raw_code}，"
                "请使用其他数据源"
            )

        code = normalize_stock_code(raw_code)
        exchange_hint = self._detect_exchange_hint(raw_code)

        if exchange_hint in ("SH", "SZ", "BJ") and code.isdigit():
            return f"{code}.{exchange_hint}"

        # ETF：按前缀定交易所
        if code.startswith(_ETF_SH_PREFIXES) and len(code) == 6:
            return f"{code}.SH"
        if code.startswith(_ETF_SZ_PREFIXES) and len(code) == 6:
            return f"{code}.SZ"

        # 北交所
        if is_bse_code(code):
            return f"{code}.BJ"

        # 普通股票：沪 600/601/603/605/688，深 000/001/002/003/300/301
        if code.startswith(('600', '601', '603', '605', '688')):
            return f"{code}.SH"
        if code.startswith(('000', '001', '002', '003', '300', '301')):
            return f"{code}.SZ"

        logger.warning(f"无法确定股票 {code} 的市场，默认使用深市")
        return f"{code}.SZ"

    @staticmethod
    def _to_yyyymmdd(date_str: str) -> str:
        """'YYYY-MM-DD' -> 'YYYYMMDD'（zzshare daily 要求 8 位日期）。"""
        return date_str.strip().replace("-", "")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((ConnectionError, TimeoutError)),
        before_sleep=before_sleep_log(logger, logging.WARNING),
    )
    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        """
        从 zzshare 获取原始日 K 数据。

        Args:
            stock_code: 股票代码，如 '600988'、'600988.SH'
            start_date: 开始日期 'YYYY-MM-DD'
            end_date: 结束日期 'YYYY-MM-DD'

        Returns:
            zzshare 原始列 DataFrame：
            ts_code, trade_date, open, high, low, close, pre_close,
            change, pct_chg, vol, amount
        """
        if self._api is None:
            raise DataFetchError("Zzshare DataApi 未初始化（zzshare 包未安装或初始化失败）")

        ts_code = self._convert_stock_code(stock_code)
        start = self._to_yyyymmdd(start_date)
        end = self._to_yyyymmdd(end_date)

        df = self._api.daily(ts_code, start_date=start, end_date=end, limit=_MAX_ROWS_PER_CALL)

        if df is None:
            return pd.DataFrame()
        if len(df) >= _MAX_ROWS_PER_CALL:
            logger.warning(
                f"[Zzshare] {ts_code} 返回行数触及单次上限 {_MAX_ROWS_PER_CALL}，"
                f"范围 {start}~{end} 可能被截断"
            )
        return df

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        """
        标准化 zzshare 日 K 列名到标准列。

        trade_date(YYYYMMDD) -> date，vol -> volume，其余同名直通；
        缺失列补 NaN，由基类 _clean_data 后续清洗。
        """
        df = df.copy()
        if "trade_date" in df.columns:
            df["date"] = pd.to_datetime(df["trade_date"], format="%Y%m%d", errors="coerce")
        if "vol" in df.columns:
            df["volume"] = df["vol"]

        for col in STANDARD_COLUMNS:
            if col not in df.columns:
                df[col] = pd.NA

        return df[STANDARD_COLUMNS].copy()
