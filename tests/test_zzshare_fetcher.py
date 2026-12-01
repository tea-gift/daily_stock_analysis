# -*- coding: utf-8 -*-
"""Tests for the zzshare daily K-line fetcher (offline; no network calls)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from data_provider.zzshare_fetcher import ZzshareFetcher


def _raw_daily_df() -> pd.DataFrame:
    # 实测返回列（600988.SH，2026-11-24~2026-12-01，倒序）
    return pd.DataFrame(
        [
            {
                "ts_code": "600988.SH",
                "trade_date": "20261201",
                "open": 37.57,
                "high": 38.82,
                "low": 36.31,
                "close": 37.86,
                "pre_close": 37.93,
                "change": -0.07,
                "pct_chg": -0.18455,
                "vol": 37901240.0,
                "amount": 1435233000.0,
            },
            {
                "ts_code": "600988.SH",
                "trade_date": "20261130",
                "open": 37.57,
                "high": 38.82,
                "low": 36.31,
                "close": 37.93,
                "pre_close": 37.60,
                "change": 0.33,
                "pct_chg": 0.87766,
                "vol": 60036094.0,
                "amount": 2251311642.31,
            },
        ]
    )


class _FakeDataApi:
    """Stand-in for zzshare DataApi; records the call, returns canned rows."""

    def __init__(self, df: pd.DataFrame):
        self.df = df
        self.calls = []

    def daily(self, ts_code, start_date=None, end_date=None, limit=None, **kwargs):
        self.calls.append(
            {"ts_code": ts_code, "start_date": start_date, "end_date": end_date, "limit": limit}
        )
        return self.df.copy()


def _fetcher_with_fake_api(df: pd.DataFrame | None = None) -> ZzshareFetcher:
    fetcher = ZzshareFetcher.__new__(ZzshareFetcher)
    fetcher._timeout = 10
    fetcher._api = _FakeDataApi(df if df is not None else _raw_daily_df())
    return fetcher


def test_normalize_maps_zzshare_columns_to_standard_columns() -> None:
    fetcher = _fetcher_with_fake_api()
    df = fetcher._normalize_data(_raw_daily_df(), "600988.SH")

    assert list(df.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "pct_chg",
    ]
    assert df.iloc[0]["date"] == pd.Timestamp("2026-12-01")
    assert df.iloc[0]["close"] == pytest.approx(37.86)
    assert df.iloc[0]["volume"] == pytest.approx(37901240.0)
    assert df.iloc[0]["pct_chg"] == pytest.approx(-0.18455)


def test_get_daily_data_uses_yyyymmdd_range_and_sorts_ascending() -> None:
    fetcher = _fetcher_with_fake_api()
    df = fetcher.get_daily_data("600988.SH", start_date="2026-11-24", end_date="2026-12-01")

    call = fetcher._api.calls[0]
    assert call["ts_code"] == "600988.SH"
    assert call["start_date"] == "20261124"
    assert call["end_date"] == "20261201"
    assert not df.empty
    assert df.iloc[0]["date"] == pd.Timestamp("2026-11-30")
    assert df.iloc[-1]["date"] == pd.Timestamp("2026-12-01")
    assert df.iloc[-1]["close"] == pytest.approx(37.86)
    assert "ma5" in df.columns


def test_convert_stock_code_supports_a_share_markets() -> None:
    fetcher = _fetcher_with_fake_api()
    assert fetcher._convert_stock_code("600988") == "600988.SH"
    assert fetcher._convert_stock_code("600988.SH") == "600988.SH"
    assert fetcher._convert_stock_code("000001") == "000001.SZ"
    assert fetcher._convert_stock_code("920748") == "920748.BJ"
    assert fetcher._convert_stock_code("300750") == "300750.SZ"
    assert fetcher._convert_stock_code("688001") == "688001.SH"


def test_convert_stock_code_rejects_non_a_share() -> None:
    fetcher = _fetcher_with_fake_api()
    with pytest.raises(Exception, match="只支持 A 股"):
        fetcher._convert_stock_code("AAPL")
    with pytest.raises(Exception, match="只支持 A 股"):
        fetcher._convert_stock_code("HK00700")


def test_unavailable_without_api() -> None:
    fetcher = ZzshareFetcher.__new__(ZzshareFetcher)
    fetcher._timeout = 10
    fetcher._api = None
    assert fetcher.is_available() is False
    with pytest.raises(Exception, match="未初始化"):
        fetcher._fetch_raw_data("600988", "2026-11-24", "2026-12-01")


def _read_priority_from_fresh_process(value: str | None) -> int:
    env = os.environ.copy()
    if value is None:
        env.pop("ZZSHARE_PRIORITY", None)
    else:
        env["ZZSHARE_PRIORITY"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from data_provider.zzshare_fetcher import ZzshareFetcher; "
                "print(ZzshareFetcher().priority)"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return int(result.stdout.strip().splitlines()[-1])


def test_zzshare_priority_defaults_to_backup_slot_and_allows_override() -> None:
    assert _read_priority_from_fresh_process(None) == 2
    assert _read_priority_from_fresh_process("0") == 0
