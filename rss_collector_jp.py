# rss_collector_jp.py

import os
import sys
import time
import gc
import traceback
from datetime import datetime
import pandas as pd
import win32com.client
import pywintypes

# プロジェクトルートをインポートパスに追加
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.append(current_dir)

# Streamlitのsecretsを非GUIバッチ環境用にフォールバック
import toml
secrets_path = os.path.join(current_dir, ".streamlit", "secrets.toml")
if os.path.exists(secrets_path):
    try:
        import streamlit as st
        st.secrets = toml.load(secrets_path)
    except Exception:
        pass

from config import settings
from data_access.local_db import save_price_db, load_price_db_ledger
from data_access.sheets_api import (
    get_sector_spreadsheet,
    load_extra_tickers_from_sheets,
    load_sector_master_from_sheets,
    load_holdings_from_sheets,
    upload_sync_log_to_drive
)
# 分離した保有株収集コア関数をインポート
from sync_holdings_jp import collect_and_save_holdings

# ─── データ収集の設定パラメータ ───
TIMEFRAMES = ["1d", "60m", "5m", "1m"]

DEFAULT_BARS_LIMIT = {
    "1d": 2500,       # 最大10年
    "60m": 2900,      # 最大2年
    "5m": 1500,       # 最大31日間
    "1m": 2300        # 最大9日間
}

RSS_INTERVAL_MAP = {
    "1d": "D",
    "60m": "60M",
    "5m": "5M",
    "1m": "1M"
}

# COMビジー発生時に直後のクールダウンを延長するためのフラグ
_com_busy_detected = False


# ─── 🛠️ COM通信の防護用自動リトライラッパー ───
def execute_com_safely(func, *args, max_retries=5, delay=1.0):
    """COM呼び出し時にビジーや一時的なプロパティ解決失敗が発生した場合に安全に待機・再試行するラッパー"""
    global _com_busy_detected
    last_ex = None
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args)
        except pywintypes.com_error as e:
            last_ex = e
            hresult = e.hresult
            if hresult in [-2147418111, -2147352567]:
                _com_busy_detected = True
                print(f"    ⚠️ [COMビジー検出] リトライ #{attempt}/{max_retries}. {delay}秒待機後に再試行します。")
                time.sleep(delay)
            else:
                raise e
        except AttributeError as e:
            # Excel計算タイミング等による一時的な Range.Value 解決エラーもリトライ対象にする
            last_ex = e
            _com_busy_detected = True
            print(f"    ⚠️ [COM一時エラー検出: {e}] リトライ #{attempt}/{max_retries}. {delay}秒待機後に再試行します。")
            time.sleep(delay)
        except Exception as e:
            raise e
    if last_ex:
        raise last_ex


def _adaptive_sleep(normal_sec: float = 1.0, busy_sec: float = 2.0):
    """通常時は指定秒数のみ待機し、COMビジー直後のみ長めにクールダウンする"""
    global _com_busy_detected
    if _com_busy_detected:
        _com_busy_detected = False
        time.sleep(busy_sec)
    else:
        time.sleep(normal_sec)


# ─── 🧹 Excel状態監視ヘルパー ───
def wait_for_excel_ready(excel, timeout=5.0):
    """ExcelのReadyプロパティがTrueを返すまで待機するヘルパー"""
    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            if excel.Ready:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def find_last_row_by_reading(ws, col_idx: int, max_search_row: int) -> int:
    """指定列のデータをメモリに一括で読み込み、有効な最下部行を判定します。"""
    try:
        def read_col():
            return ws.Range(ws.Cells(1, col_idx), ws.Cells(max_search_row, col_idx)).Value
        vals = execute_com_safely(read_col)
        if not vals or not isinstance(vals, tuple):
            return 1
        
        for r_idx in range(len(vals) - 1, -1, -1):
            val = vals[r_idx][0]
            if val is not None:
                val_str = str(val).strip()
                if val_str != "" and not val_str.startswith("-214") and not val_str.startswith("#"):
                    return r_idx + 1
    except Exception:
        pass
    return 1


def load_all_collection_tickers_from_sheets() -> list:
    print("📡 [1/5] Google Sheetsから日本株収集対象の監視銘柄リストを読み込み中...")
    tickers = set()

    try:
        sector_master = load_sector_master_from_sheets(is_jp=True)
        for sname, t_list in sector_master.items():
            for t in t_list: tickers.add(str(t).strip().upper())
    except Exception as e:
        print(f"  ⚠️ sector_JPシートの読み込みスキップ: {e}")

    try:
        extra_df = load_extra_tickers_from_sheets()
        if not extra_df.empty:
            for t in extra_df["銘柄コード"].dropna(): tickers.add(str(t).strip().upper())
    except Exception as e:
        print(f"  ⚠️ extra_tickersシートの読み込みスキップ: {e}")

    try:
        sh = get_sector_spreadsheet()
        if sh:
            ws_topix = sh.worksheet("topix500")
            records = ws_topix.get_all_records()
            for r in records:
                code = str(r.get("銘柄コード", "")).strip().upper()
                if code: tickers.add(code)
    except Exception as e:
        print(f"  ⚠️ topix500シートの読み込みスキップ: {e}")

    # 保有銘柄シート（my_holdings）の銘柄コードも監視対象へ合流
    try:
        holdings_df = load_holdings_from_sheets()
        if not holdings_df.empty and "銘柄コード" in holdings_df.columns:
            for t in holdings_df["銘柄コード"].dropna():
                tickers.add(str(t).strip().upper())
    except Exception as e:
        print(f"  ⚠️ my_holdingsシートの読み込みスキップ: {e}")

    cleaned_list = sorted([t for t in tickers if t and t.isalnum()])
    print(f"  ✅ 監視ティッカーの統合マージ完了。総計: {len(cleaned_list)} 銘柄")
    return cleaned_list


# ─── 🚀 基準銘柄(1306)を用いた実営業日ベースの実測型バー数算出 ───
def measure_actual_needed_bars_with_benchmark(interval: str, last_updates_map: dict, tickers: list, excel, wb, log_func) -> int:
    default_limit = DEFAULT_BARS_LIMIT[interval]
    
    if not last_updates_map:
        log_func(f"  💡 過去の同期履歴がないため、デフォルト最大値（{default_limit}本）を要求します。")
        return default_limit

    ws = None
    try:
        valid_dates = []
        active_tickers = set(tickers)
        
        for t, d_str in last_updates_map.items():
            if t not in active_tickers:
                continue
            try:
                valid_dates.append(pd.to_datetime(d_str))
            except Exception:
                pass
        
        if not valid_dates:
            log_func(f"  💡 有効な更新日時が存在しないため、デフォルト最大値（{default_limit}本）を要求します。")
            return default_limit
            
        last_dt = min(valid_dates)
        log_func(f"  🔎 基準とする前回同期日時: {last_dt.strftime('%Y-%m-%d %H:%M:%S')}")

        def add_sheet():
            return wb.Sheets.Add()
        ws = execute_com_safely(add_sheet)
        time.sleep(0.5)
        
        rss_code = RSS_INTERVAL_MAP[interval]
        formula = f'=RssChart(,"1306","{rss_code}",{default_limit})'
        
        def write_test_formula():
            ws.Cells(1, 1).Value = formula
        execute_com_safely(write_test_formula)
        
        def force_calculate():
            excel.Calculate()
        execute_com_safely(force_calculate)
        
        start_time = time.time()
        all_loaded = False
        last_row_limit = 1
        
        while time.time() - start_time < 30.0:
            last_row_limit = find_last_row_by_reading(ws, 4, default_limit + 50)
            
            if last_row_limit >= 3:
                try:
                    val_date = ws.Cells(3, 4).Value
                    val_close = ws.Cells(3, 9).Value
                    if val_date is not None and val_close is not None:
                        all_loaded = True
                        break
                except Exception:
                    pass
            time.sleep(1.0)
            
        if not all_loaded:
            log_func("  ⚠️ 基準銘柄(1306)の展開がタイムアウトしました。デフォルト最大値を使用します。")
            return default_limit
            
        try:
            def read_dates():
                return ws.Range(ws.Cells(1, 4), ws.Cells(last_row_limit, 4)).Value
            data_range = execute_com_safely(read_dates)
            dates_list = [row[0] for row in data_range if row and row[0] is not None]
        except Exception as e_read:
            log_func(f"  ⚠️ 基準データの読み込みに失敗しました: {e_read}。デフォルト最大値を使用します。")
            return default_limit

        actual_needed_bars = 0
        for dt_val in dates_list:
            try:
                dt = pd.to_datetime(dt_val)
                if dt >= last_dt:
                    actual_needed_bars += 1
            except Exception:
                pass
                
        log_func(f"  📈 前回同期以降に発生した実際のバー数（実測）: {actual_needed_bars} 本")
        
        overlap_margins = {
            "1d": 1,
            "60m": 5,
            "5m": 60,
            "1m": 300
        }
        margin = overlap_margins.get(interval, 5)
        
        limit_bars = int((actual_needed_bars + margin) * 1.2)
        limit_bars = min(max(limit_bars, 10), 3000)
        
        log_func(f"  🎯 決定された安全要求バー数（実測 {actual_needed_bars} + 重複 {margin}）× 1.2バッファ ➔ {limit_bars} 本")
        return limit_bars

    except Exception as ex:
        log_func(f"  ⚠️ 実測算出処理中に致命的例外が発生しました: {ex}。デフォルト最大値を使用します。")
        return default_limit
    finally:
        if ws is not None:
            try:
                def clear_test_formula():
                    ws.Cells(1, 1).Value = ""
                execute_com_safely(clear_test_formula)

                def force_calculate_clear():
                    excel.Calculate()
                execute_com_safely(force_calculate_clear)
                time.sleep(0.1)

                def delete_sheet():
                    ws.Delete()
                execute_com_safely(delete_sheet)

                wait_for_excel_ready(excel)
                _adaptive_sleep(normal_sec=3.0, busy_sec=5.0)
            except Exception:
                pass


def collect_data_via_excel_rss(tickers: list, interval: str, limit_bars: int, log_func, excel, wb) -> pd.DataFrame:
    """
    1時間足につき1枚のワークシートを使い回しながら数式を書き込み、
    無応答(20秒)・停滞(30秒)検知と2段階リトライで安全にデータ吸い出しを行います。
    """
    global _com_busy_detected
    rss_code = RSS_INTERVAL_MAP[interval]
    batch_size = 25
    timeout = 120.0
    no_response_timeout = 20.0  # 20秒経過しても全銘柄が未展開なら、取りこぼしとみなして即リトライ
    stall_timeout = 30.0        # 一部展開後に30秒間まったく進捗しなければ即リトライ
    max_batch_attempts = 4      # 0:初回, 1:軽リトライ1, 2:軽リトライ2, 3:重いリトライ(シート作り直し)
    
    log_func(f"📡 [RSS] 【{interval}】のデータ取得を開始します... (要求バー数: {limit_bars}本 / バッチサイズ: {batch_size})")

    def is_valid_numeric(val):
        if val is None:
            return False
        if isinstance(val, (int, float)):
            return True
        try:
            float(str(val).strip().replace(',', ''))
            return True
        except ValueError:
            return False

    def force_calculate():
        excel.Calculate()

    def clear_sheet_formulas(target_ws, total_cols: int, wait_normal: float = 4.0, wait_busy: float = 6.0):
        """シートを削除せずに数式だけをクリアし、RSS通信登録を安全に解除して待機する"""
        if target_ws is None:
            return
        clear_row = [["" for _ in range(total_cols)]]
        def _clear():
            target_ws.Range(target_ws.Cells(1, 1), target_ws.Cells(1, total_cols)).Value = clear_row
        execute_com_safely(_clear)
        execute_com_safely(force_calculate)
        wait_for_excel_ready(excel)
        _adaptive_sleep(normal_sec=wait_normal, busy_sec=wait_busy)

    def delete_worksheet(target_ws, total_cols: int):
        """シート上の数式をクリアしてから物理削除する（時間足終了時・重いリトライ時のみ使用）"""
        if target_ws is None:
            return
        try:
            log_func("    🧹 楽天RSSのバックグラウンド通信を安全に登録解除中...")
            clear_row = [["" for _ in range(total_cols)]]
            def _clear():
                target_ws.Range(target_ws.Cells(1, 1), target_ws.Cells(1, total_cols)).Value = clear_row
            execute_com_safely(_clear)
            execute_com_safely(force_calculate)
            time.sleep(0.1)

            def _del():
                target_ws.Delete()
            execute_com_safely(_del)
            log_func("    🧹 テンポラリワークシートを物理削除しました。")

            wait_for_excel_ready(excel)
            _adaptive_sleep(normal_sec=1.0, busy_sec=2.0)
        except Exception as e_close:
            log_func(f"    ⚠️ シート削除時にエラー検知: {e_close}")

    all_downloaded_rows = []
    total_tickers = len(tickers)
    col_step = 10
    max_total_cols = batch_size * col_step
    check_rows = min(limit_bars + 20, 3050)

    ws = None
    try:
        # 時間足につき1枚だけシートを作成して使い回す
        def add_sheet_once():
            return wb.Sheets.Add()
        ws = execute_com_safely(add_sheet_once)
        wait_for_excel_ready(excel)
        time.sleep(1.0)

        for b_idx in range(0, total_tickers, batch_size):
            chunk = tickers[b_idx : b_idx + batch_size]
            batch_num = b_idx // batch_size + 1
            total_batches = (total_tickers - 1) // batch_size + 1
            log_func(f"  -> バッチ {batch_num} / {total_batches} ({len(chunk)} 銘柄) を処理中...")

            N = len(chunk)
            formulas_row = [["" for _ in range(N * col_step)]]
            for i, ticker in enumerate(chunk):
                col_idx = i * col_step
                formulas_row[0][col_idx] = f'=RssChart(,"{ticker}","{rss_code}",{limit_bars})'

            batch_loaded = False
            completed_matrix = None
            last_unloaded_tickers = list(chunk)

            for attempt in range(max_batch_attempts):
                if attempt in (1, 2):
                    log_func(f"    🔄 [軽いリトライ {attempt}/2] 数式を一旦クリアして再要求します...")
                    clear_sheet_formulas(ws, N * col_step, wait_normal=7.0, wait_busy=10.0)
                elif attempt == 3:
                    log_func("    🔄 [重いリトライ] シートを作り直して再要求します...")
                    was_busy = _com_busy_detected
                    delete_worksheet(ws, max_total_cols)
                    ws = None
                    wait_sec = 25.0 if (was_busy or _com_busy_detected) else 15.0
                    _com_busy_detected = False
                    log_func(f"    ⏳ RSS通信リセットのため {wait_sec:.0f}秒 待機中...")
                    time.sleep(wait_sec)
                    ws = execute_com_safely(add_sheet_once)
                    wait_for_excel_ready(excel)
                    time.sleep(2.0)

                def write_formulas():
                    ws.Range(ws.Cells(1, 1), ws.Cells(1, N * col_step)).Value = formulas_row
                execute_com_safely(write_formulas)
                execute_com_safely(force_calculate)

                if _com_busy_detected:
                    _adaptive_sleep(normal_sec=0.5, busy_sec=1.5)

                start_time = time.time()
                last_progress_time = start_time
                min_unloaded_count = len(chunk)
                need_retry = False

                while True:
                    elapsed = time.time() - start_time
                    all_loaded = True
                    unloaded_tickers = []

                    def get_range_values():
                        return ws.Range(ws.Cells(1, 1), ws.Cells(check_rows, N * col_step)).Value
                    all_matrix = execute_com_safely(get_range_values)

                    if not all_matrix or not isinstance(all_matrix, tuple) or len(all_matrix) < 3:
                        all_loaded = False
                        unloaded_tickers = list(chunk)
                    else:
                        for i, ticker in enumerate(chunk):
                            col_idx = i * col_step
                            open_idx = col_idx + 5
                            close_idx = col_idx + 8
                            val_open = None
                            val_close = None
                            
                            for r_idx in range(len(all_matrix) - 1, 1, -1):
                                row_data = all_matrix[r_idx]
                                temp_open = row_data[open_idx] if open_idx < len(row_data) else None
                                temp_close = row_data[close_idx] if close_idx < len(row_data) else None
                                
                                if is_valid_numeric(temp_open) and is_valid_numeric(temp_close):
                                    val_open = temp_open
                                    val_close = temp_close
                                    break

                            if val_open is None or val_close is None:
                                all_loaded = False
                                unloaded_tickers.append(ticker)

                    last_unloaded_tickers = unloaded_tickers

                    if len(unloaded_tickers) < min_unloaded_count:
                        min_unloaded_count = len(unloaded_tickers)
                        last_progress_time = time.time()

                    if all_loaded:
                        log_func(f"    🎉 [完了] バッチ {batch_num} 内の全銘柄のロード完了が確認されました。")
                        completed_matrix = all_matrix
                        batch_loaded = True
                        break

                    if unloaded_tickers:
                        log_func(f"      ⏳ ロード未完了（待機中）: 残り {len(unloaded_tickers)} / {len(chunk)} 銘柄 {unloaded_tickers[:10]}...")

                    # 1. 全滅無応答見切り（20秒経過しても全銘柄未展開）
                    if len(unloaded_tickers) == len(chunk) and elapsed >= no_response_timeout:
                        if attempt < max_batch_attempts - 1:
                            log_func(f"    ⚠️ {no_response_timeout:.0f}秒経過しても展開が始まらないため、取りこぼしとみなしてリトライします。")
                            need_retry = True
                            break

                    # 2. 進捗停滞見切り（一部だけ残って30秒間進捗なし）
                    if len(unloaded_tickers) > 0 and (time.time() - last_progress_time) >= stall_timeout:
                        if attempt < max_batch_attempts - 1:
                            log_func(f"    ⚠️ 残り {len(unloaded_tickers)} 銘柄から{stall_timeout:.0f}秒間進捗がないため、リトライします。")
                            need_retry = True
                            break

                    # 3. 全体タイムアウト（120秒）
                    if elapsed > timeout:
                        if attempt < max_batch_attempts - 1:
                            log_func(f"    ⚠️ 制限時間（{timeout:.0f}秒）内に完了しなかったため、リトライします。")
                            need_retry = True
                            break
                        else:
                            raise TimeoutError(
                                f"バッチ {batch_num} のデータ展開が制限時間（{timeout}秒）内に完了しませんでした。\n"
                                f"未展開またはエラーの可能性がある銘柄リスト: {unloaded_tickers}"
                            )

                    time.sleep(5.0)

                if batch_loaded:
                    break

                if not need_retry and attempt == max_batch_attempts - 1:
                    raise TimeoutError(
                        f"バッチ {batch_num} のデータ展開が制限時間内に完了しませんでした。\n"
                        f"未展開またはエラーの可能性がある銘柄リスト: {last_unloaded_tickers}"
                    )

            if not batch_loaded or completed_matrix is None:
                raise TimeoutError(
                    f"バッチ {batch_num} のデータ展開がリトライ後も完了しませんでした。\n"
                    f"未展開またはエラーの可能性がある銘柄リスト: {last_unloaded_tickers}"
                )

            log_func("    📥 メモリ吸い上げ処理を開始します（一括取得済みデータから高速抽出）...")
            data_rows_only = completed_matrix[1:]
            for i, ticker in enumerate(chunk):
                start_c = i * col_step
                end_c = start_c + 10
                try:
                    ticker_rows = [row[start_c:end_c] for row in data_rows_only]
                    df_item = pd.DataFrame(ticker_rows)
                    if len(df_item.columns) >= 10:
                        df_extracted = pd.DataFrame()
                        
                        if interval == "1d":
                            df_extracted["date"] = df_item.iloc[:, 3] 
                        else:
                            df_extracted["date"] = df_item.iloc[:, 3].astype(str) + " " + df_item.iloc[:, 4].astype(str)
                        
                        df_extracted["open"] = df_item.iloc[:, 5]   
                        df_extracted["high"] = df_item.iloc[:, 6]   
                        df_extracted["low"] = df_item.iloc[:, 7]    
                        df_extracted["close"] = df_item.iloc[:, 8]  
                        df_extracted["volume"] = df_item.iloc[:, 9] 
                        df_extracted["ticker"] = ticker
                        
                        df_extracted["date"] = pd.to_datetime(df_extracted["date"], errors="coerce", format="mixed")
                        for col in ["open", "high", "low", "close", "volume"]:
                            df_extracted[col] = pd.to_numeric(df_extracted[col], errors="coerce")
                            
                        df_extracted = df_extracted.dropna(subset=["date", "close"])
                        after_cnt = len(df_extracted)
                        
                        if not df_extracted.empty:
                            all_downloaded_rows.append(df_extracted)
                            log_func(f"      ✅ {ticker}: {after_cnt:,} 行パース完了")
                    
                    del df_item
                except Exception as ex:
                    log_func(f"      🚨 銘柄 [{ticker}] の吸い上げ中に例外エラー: {ex}")
                    raise ex

            del completed_matrix, data_rows_only

            # 最終バッチ以外はシートを消さず、数式クリア＆待機のみで次のバッチへ引き継ぐ
            if batch_num < total_batches:
                log_func("    🧹 バッチ数式をクリアし、次のバッチに備えて待機中...")
                clear_sheet_formulas(ws, N * col_step, wait_normal=4.0, wait_busy=6.0)

            gc.collect()

    except Exception as e_batch:
        log_func(f"  ❌ 【システムエラー】データ取得中に致命的なエラーを検出しました: {e_batch}")
        raise e_batch

    finally:
        # 時間足の全バッチ終了時（またはエラー時）に1回だけシートを削除
        delete_worksheet(ws, max_total_cols)
        ws = None
        gc.collect()

    if not all_downloaded_rows:
        return pd.DataFrame()

    combined_df = pd.concat(all_downloaded_rows, ignore_index=True)
    return combined_df.sort_values(["ticker", "date"]).reset_index(drop=True)


def main():
    print("=====================================================================")
    print("🚀 楽天RSS・日本株 全体同期エンジン 起動（株価収集 ＋ 保有株自動同期）")
    print(f"🕒 実行開始日時: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=====================================================================")
    
    logs_accumulator = []
    def log(msg):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line)
        logs_accumulator.append(line)

    try:
        raw_tickers = load_all_collection_tickers_from_sheets()
        if not raw_tickers:
            log("❌ 収集対象の銘柄が1件も存在しないため、終了します。")
            return

        # ── 💡【自律型統合マスター（stock_master）による事前バリデーション（水際対策）】 ──
        # ※新上場銘柄（642A等）もTradingView即時照合により正常に通過
        from core.collector import get_jpx_truly_all_symbols
        jpx_active_set = get_jpx_truly_all_symbols()

        if jpx_active_set:
            tickers = [t for t in raw_tickers if t in jpx_active_set]
            invalid_tickers = [t for t in raw_tickers if t not in jpx_active_set]
            if invalid_tickers:
                log(f"⚠️ 【上場廃止事前検知】以下の銘柄はアクティブ上場マスタに存在しないため除外しました: {invalid_tickers}")
            log(f"  🎯 事前バリデーション通過: {len(tickers):,} 銘柄（上場廃止除外: {len(invalid_tickers)} 銘柄）")
        else:
            log("⚠️ 上場アクティブマスタが取得できなかったため、シートの全銘柄をそのまま使用します。")
            tickers = raw_tickers

        excel = None
        wb = None
        try:
            excel = win32com.client.GetActiveObject("Excel.Application")
            excel.DisplayAlerts = False
        except Exception:
            try:
                excel = win32com.client.GetObject(Class="Excel.Application")
                excel.DisplayAlerts = False
            except Exception as e:
                raise RuntimeError("ExcelのCOM接続に失敗しました。MarketSpeed II および Excel を起動して接続をONにしてください。") from e

        try:
            excel.Calculation = -4105
        except Exception:
            pass

        def create_wb():
            return excel.Workbooks.Add()
        wb = execute_com_safely(create_wb)

        # 1. 各時間足の株価データを順次収集（※エラー時はフェイルファストで即時停止）
        for idx, interval in enumerate(TIMEFRAMES):
            if idx > 0:
                log(f"⏳ 次の時間足（{interval}）へ移行する前に、RSS通信の安定化のため 12.0秒 待機します...")
                time.sleep(12.0)

            log(f"⏱️ 【{interval}】のデータ収集を開始します...")
            
            ledger = load_price_db_ledger(interval, is_jp=True, is_raw=False)
            last_updates_map = ledger.get("last_updates_map", {}) if ledger else {}

            log("📡 基準銘柄(1306)を用いた動的な必要バー数の算出を開始します...")
            limit_bars = measure_actual_needed_bars_with_benchmark(interval, last_updates_map, tickers, excel, wb, log)

            df_new = collect_data_via_excel_rss(tickers, interval, limit_bars, log, excel, wb)

            if df_new.empty:
                log(f"  📥 【{interval}】 新規取得・差分データはありませんでした。")
                continue
                
            log(f"  📥 【{interval}】 ダウンロード成功。新規差分データ: {len(df_new):,} 行")

            log(f"  🛠️ 【{interval}】 差分ParquetファイルをGoogleドライブへ保存中...")
            success, msg = save_price_db(df_new, interval, is_jp=True, is_raw=False)
            if success:
                log(f"  ✅ 【{interval}】 データの保存同期および台帳更新に成功しました。")
            else:
                raise IOError(f"Googleドライブへの一括保存に失敗しました: {msg}")

        # 2. 一時ブックのクローズ
        if wb is not None:
            try:
                def close_wb():
                    wb.Close(SaveChanges=False)
                execute_com_safely(close_wb)
            except Exception:
                pass
        wb = None

        # 3. 株価収集完了後、保有株を一括同期
        log("\n💼 続いて、保有銘柄（my_holdings）の自動同期を実行します...")
        collect_and_save_holdings(excel=excel, log_func=log)

        excel = None
        gc.collect()

        # 4. 全て正常終了時、SUCCESSログを転送
        log("📤 すべての処理が正常終了しました。同期完了ログをGoogleドライブへアップロード中...")
        log_filename = upload_sync_log_to_drive(logs_accumulator, is_jp=True, prefix="jp_rss_diff_sync_SUCCESS")
        if log_filename:
            print(f"  ✅ 正常完了ログファイル '{log_filename}' をGoogleドライブに正常転送しました。")

    except Exception as ex:
        log("\n🚨 【致命的エラー】同期処理中に回復不能なエラーを検知したため、処理を強制終了しました。")
        log(f"  💥 エラー内容: {ex}")
        tb_str = traceback.format_exc()
        for line in tb_str.splitlines():
            log(f"    {line}")
            
        try:
            log_filename = upload_sync_log_to_drive(logs_accumulator, is_jp=True, prefix="jp_rss_diff_sync_ERROR")
            if log_filename:
                print(f"  ✅ エラー詳細ログファイル '{log_filename}' をGoogleドライブに強制転送完了しました。")
        except Exception:
            pass
            
        sys.exit(1)


if __name__ == "__main__":
    main()