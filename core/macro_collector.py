# core/macro_collector.py

import pandas as pd
import numpy as np
import yfinance as yf
import streamlit as st
from config import settings

PERIOD_MAPPING = {
    "1ヶ月": "1mo",
    "3ヶ月": "3mo",
    "6ヶ月": "6mo",
    "1年": "1y",
    "3年": "5y",
    "全期間": "max"
}

TV_NBARS_MAPPING = {
    "1ヶ月": 400,
    "3ヶ月": 450,
    "6ヶ月": 500,
    "1年": 600,
    "3年": 1100,
    "全期間": 3000
}

# TradingView優先で取得するマクロ指標のマッピング {ラベル: (symbol, exchange)}
TV_MACRO_SYMBOLS = {
    "USD/JPY": ("USDJPY", "FX_IDC"),
    "ドル指数": ("DXY", "TVC"),
    "米10年金利": ("US10Y", "TVC"),
    "米2年金利": ("US02Y", "TVC"),
    "VIX指数": ("VIX", "TVC"),
    "S&P500": ("SPX", "TVC"),
    "NASDAQ100": ("NDX", "TVC"),
    "SOX指数": ("SOX", "NASDAQ"),
}


def _fetch_tv_daily_df(
    tv,
    symbol: str,
    exchange: str,
    n_bars: int = 600,
    tz_name: str = "America/New_York",
    add_sma: bool = False
) -> pd.DataFrame:
    """
    tvDatafeed を用いて指定シンボルの日足データを取得します。
    失敗時は空の DataFrame を返します。
    """
    if tv is None:
        return pd.DataFrame()

    try:
        from tvDatafeed import Interval
        df_tv = tv.get_hist(
            symbol=symbol,
            exchange=exchange,
            interval=Interval.in_daily,
            n_bars=n_bars
        )
        if df_tv is None or df_tv.empty:
            return pd.DataFrame()

        df_out = df_tv.reset_index().copy()
        df_out.columns = [str(c).lower().strip() for c in df_out.columns]
        date_col = next((c for c in df_out.columns if "date" in c or "time" in c or "index" in c), None)
        if not date_col:
            return pd.DataFrame()

        df_out = df_out.rename(columns={date_col: "date"})
        dt_series = pd.to_datetime(df_out["date"], errors="coerce")
        if getattr(dt_series.dt, "tz", None) is not None:
            dt_series = dt_series.dt.tz_convert(tz_name).dt.tz_localize(None)
        df_out["date"] = dt_series.dt.normalize()

        for num_c in ["open", "high", "low", "close", "volume"]:
            if num_c in df_out.columns:
                df_out[num_c] = pd.to_numeric(df_out[num_c], errors="coerce")

        df_out = (
            df_out.dropna(subset=["date", "close"])
            .drop_duplicates(subset=["date"], keep="last")
            .sort_values("date")
            .reset_index(drop=True)
        )
        if df_out.empty:
            return pd.DataFrame()

        if add_sma:
            df_out["sma25"] = df_out["close"].rolling(window=25, min_periods=1).mean()
            df_out["sma75"] = df_out["close"].rolling(window=75, min_periods=1).mean()
            df_out["sma200"] = df_out["close"].rolling(window=200, min_periods=1).mean()

        return df_out
    except Exception as e:
        print(f"⚠️ [macro_collector] tvDatafeed {exchange}:{symbol} 取得失敗（yfinanceへフォールバック）: {e}")
        return pd.DataFrame()


def _fetch_nikkei225_via_tvdatafeed(period_label: str = "1年", tv=None) -> pd.DataFrame:
    """
    tvDatafeed を用いて日経平均（TVC:NI225）の日足データを取得し、
    SMA(25/75/200) を付与して返します。失敗時は空の DataFrame を返します。
    """
    if tv is None:
        try:
            from tvDatafeed import TvDatafeed
            tv = TvDatafeed()
        except Exception as e:
            print(f"⚠️ [macro_collector] tvDatafeed のインポート/初期化に失敗: {e}")
            return pd.DataFrame()

    n_bars = TV_NBARS_MAPPING.get(period_label, 600)
    return _fetch_tv_daily_df(
        tv=tv,
        symbol="NI225",
        exchange="TVC",
        n_bars=n_bars,
        tz_name="Asia/Tokyo",
        add_sma=True
    )


@st.cache_data(ttl=600, show_spinner=False)
def fetch_macro_market_data_ondemand(period_label: str = "1年") -> dict:
    """
    マクロ監視指標を取得し、メモリキャッシュ（TTL: 10分）します。
    - コモディティ（WTI原油、ゴールド、銅先物）: yfinance から取得
    - 日経平均・為替・金利・信用スプレッド・VIX・米国株指数:
      tvDatafeed（TradingView）を優先取得し、失敗時は yfinance にフォールバック
    """
    period_yf = PERIOD_MAPPING.get(period_label, "1y")
    n_bars = TV_NBARS_MAPPING.get(period_label, 600)

    # 1. yfinance 用ダウンロード対象シンボルのリスト化（コモディティ＋フォールバック用）
    symbols_to_fetch = set()
    for item in settings.MACRO_WATCHLIST.values():
        sym = item["symbol"]
        if sym != "HYG_LQD":
            symbols_to_fetch.add(sym)

    symbols_to_fetch.add("HYG")
    symbols_to_fetch.add("LQD")
    symbols_to_fetch.add("^N225")

    tickers_list = sorted(list(symbols_to_fetch))

    raw_dfs = {}
    try:
        df_download = yf.download(
            tickers=tickers_list,
            period=period_yf,
            interval="1d",
            auto_adjust=False,
            actions=False,
            progress=False,
            threads=True,
            timeout=20
        )
    except Exception as e:
        print(f"❌ [macro_collector] yfinanceダウンロード失敗: {e}")
        df_download = pd.DataFrame()

    if not df_download.empty:
        def extract_single_ticker_df(symbol: str) -> pd.DataFrame:
            try:
                if isinstance(df_download.columns, pd.MultiIndex):
                    if symbol in df_download.columns.levels[1] or symbol in df_download.columns.get_level_values(1):
                        sub = df_download.xs(symbol, axis=1, level=1).copy()
                    elif symbol in df_download.columns.levels[0] or symbol in df_download.columns.get_level_values(0):
                        sub = df_download[symbol].copy()
                    else:
                        return pd.DataFrame()
                else:
                    sub = df_download.copy()

                sub = sub.dropna(how="all").reset_index()
                sub.columns = [str(c).lower().strip() for c in sub.columns]
                date_col = next((c for c in sub.columns if "date" in c or "time" in c or "index" in c), None)
                if not date_col:
                    return pd.DataFrame()

                sub = sub.rename(columns={date_col: "date"})
                sub["date"] = pd.to_datetime(sub["date"]).dt.tz_localize(None)

                for num_c in ["open", "high", "low", "close", "volume"]:
                    if num_c in sub.columns:
                        sub[num_c] = pd.to_numeric(sub[num_c], errors="coerce")

                sub = sub.dropna(subset=["date", "close"]).sort_values("date").reset_index(drop=True)
                return sub
            except Exception:
                return pd.DataFrame()

        for sym in tickers_list:
            df_sym = extract_single_ticker_df(sym)
            if not df_sym.empty:
                raw_dfs[sym] = df_sym

    # 2. tvDatafeed クライアントの初期化（1回だけ生成して使い回す）
    tv = None
    try:
        from tvDatafeed import TvDatafeed
        tv = TvDatafeed()
    except Exception as e:
        print(f"⚠️ [macro_collector] tvDatafeed のインポート/初期化に失敗（全指標yfinanceフォールバック）: {e}")

    result_dict = {}

    # 3. 各マクロウォッチリスト指標の紐付け（TV優先対象はTV取得、失敗時のみyfinance）
    for label, meta in settings.MACRO_WATCHLIST.items():
        sym = meta["symbol"]
        if sym == "HYG_LQD":
            continue

        if label in TV_MACRO_SYMBOLS and tv is not None:
            tv_sym, tv_exch = TV_MACRO_SYMBOLS[label]
            df_tv = _fetch_tv_daily_df(
                tv=tv,
                symbol=tv_sym,
                exchange=tv_exch,
                n_bars=n_bars,
                tz_name="America/New_York",
                add_sma=False
            )
            if not df_tv.empty:
                result_dict[label] = df_tv
                continue

        # コモディティ、または tvDatafeed 失敗時のフォールバック
        if sym in raw_dfs:
            result_dict[label] = raw_dfs[sym]

    # 4. 合成指標 HYG/LQD レシオの算出（tvDatafeed優先、失敗時はyfinanceフォールバック）
    df_hyg_tv = pd.DataFrame()
    df_lqd_tv = pd.DataFrame()
    if tv is not None:
        df_hyg_tv = _fetch_tv_daily_df(tv, symbol="HYG", exchange="AMEX", n_bars=n_bars, tz_name="America/New_York")
        df_lqd_tv = _fetch_tv_daily_df(tv, symbol="LQD", exchange="NASDAQ", n_bars=n_bars, tz_name="America/New_York")

    if not df_hyg_tv.empty and not df_lqd_tv.empty:
        df_hyg_src = df_hyg_tv
        df_lqd_src = df_lqd_tv
    else:
        df_hyg_src = raw_dfs.get("HYG", pd.DataFrame())
        df_lqd_src = raw_dfs.get("LQD", pd.DataFrame())

    if not df_hyg_src.empty and not df_lqd_src.empty:
        df_hyg = df_hyg_src[["date", "close"]].rename(columns={"close": "hyg_close"})
        df_lqd = df_lqd_src[["date", "close"]].rename(columns={"close": "lqd_close"})
        merged_ratio = pd.merge(df_hyg, df_lqd, on="date", how="inner").sort_values("date")
        if not merged_ratio.empty:
            merged_ratio["close"] = merged_ratio["hyg_close"] / merged_ratio["lqd_close"].replace(0, np.nan)
            merged_ratio["open"] = merged_ratio["close"]
            merged_ratio["high"] = merged_ratio["close"]
            merged_ratio["low"] = merged_ratio["close"]
            result_dict["信用スプレッド"] = merged_ratio[["date", "open", "high", "low", "close"]].dropna().reset_index(drop=True)

    # 5. 日経平均（^N225）：tvDatafeed 優先、失敗時は yfinance フォールバック
    df_nk_tv = _fetch_nikkei225_via_tvdatafeed(period_label, tv=tv)
    if not df_nk_tv.empty:
        result_dict["^N225"] = df_nk_tv
    elif "^N225" in raw_dfs:
        df_nk = raw_dfs["^N225"].copy()
        df_nk["sma25"] = df_nk["close"].rolling(window=25, min_periods=1).mean()
        df_nk["sma75"] = df_nk["close"].rolling(window=75, min_periods=1).mean()
        df_nk["sma200"] = df_nk["close"].rolling(window=200, min_periods=1).mean()
        result_dict["^N225"] = df_nk

    return result_dict