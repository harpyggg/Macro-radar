# ==============================================================================
# 【目的】Project 2 自動化核心引擎 (抗超時強化版)：抓取總經與股市數據，計算 Y1 黃燈與 H2 紅燈
# 【用途】每日由 GitHub Actions 執行，含 curl/瀏覽器偽裝、NY Fed 官方備援與防當機機制
# ==============================================================================

import io
import json
import subprocess
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
import yfinance as yf

LOOKBACK_DAYS = 1300
DISPLAY_DAYS = 504
TW_TZ = timezone(timedelta(hours=8))

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def fetch_yf_close(ticker: str, start_str: str, retries: int = 3) -> pd.Series:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            raw = yf.download(ticker, start=start_str, progress=False, auto_adjust=True)
            if raw is None or raw.empty:
                raise ValueError(f"{ticker} 回傳空資料")
            s = raw["Close"].iloc[:, 0] if isinstance(raw.columns, pd.MultiIndex) else raw["Close"]
            s.index = pd.to_datetime(s.index).tz_localize(None)
            s = s.dropna()
            if len(s) < 100:
                raise ValueError(f"{ticker} 筆數不足 ({len(s)})")
            return s
        except Exception as e:
            last_err = e
            time.sleep(2 * attempt)
    raise RuntimeError(f"Yahoo Finance 抓取 {ticker} 失敗: {last_err}")


def fetch_fred_series(series_id: str, start_str: str) -> pd.Series:
    """優先用 curl (帶 cosd 縮減資料量 + 真實 Chrome 標頭)，失敗則改用 requests"""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_str}"

    # 方法 1：系統 curl（繞過 Python requests TLS 指紋限速）
    for attempt in range(1, 3):
        try:
            res = subprocess.run(
                ["curl", "-fsSL", "--max-time", "25", "-A", BROWSER_UA, url],
                capture_output=True, text=True, check=True
            )
            df = pd.read_csv(io.StringIO(res.stdout))
            df.columns = ["Date", series_id]
            df["Date"] = pd.to_datetime(df["Date"])
            df[series_id] = pd.to_numeric(df[series_id], errors="coerce")
            s = df.dropna().set_index("Date")[series_id]
            if len(s) > 0:
                return s
        except Exception as e:
            print(f"  [重試 curl] {series_id} 第{attempt}次: {e}")
            time.sleep(2)

    # 方法 2：requests 備援
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=35)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text))
        df.columns = ["Date", series_id]
        df["Date"] = pd.to_datetime(df["Date"])
        df[series_id] = pd.to_numeric(df[series_id], errors="coerce")
        s = df.dropna().set_index("Date")[series_id]
        if len(s) > 0:
            return s
    except Exception as e:
        print(f"  [WARN] FRED 無法取得 {series_id}: {e}")

    return pd.Series(dtype=float)


def fetch_nyfed_rate(rate_type: str, start_str: str) -> pd.Series:
    """紐約聯準會官方 API 備援 (rate_type: 'secured/sofr' 或 'unsecured/effr')"""
    url = f"https://markets.newyorkfed.org/api/rates/{rate_type}/search.json?startDate={start_str}"
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=25)
        resp.raise_for_status()
        items = resp.json().get("refRates", [])
        if not items:
            return pd.Series(dtype=float)
        df = pd.DataFrame(items)
        df["Date"] = pd.to_datetime(df["effectiveDate"])
        df["val"] = pd.to_numeric(df["percentRate"], errors="coerce")
        return df.dropna(subset=["val"]).set_index("Date")["val"].sort_index()
    except Exception as e:
        print(f"  [WARN] NY Fed API ({rate_type}) 失敗: {e}")
        return pd.Series(dtype=float)


def safe_round(val, decimals: int = 2):
    if val is None or pd.isna(val):
        return None
    return round(float(val), decimals)


def to_json_list(series: pd.Series, decimals: int = 2) -> list:
    return [None if pd.isna(v) else round(float(v), decimals) for v in series]


def main():
    now_tw = datetime.now(TW_TZ)
    start_str = (now_tw - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    print(f"[{now_tw.strftime('%Y-%m-%d %H:%M TW')}] 開始更新 Project 2 總經數據 (起點: {start_str})...")

    # 1. 抓取 Yahoo Finance 核心市場數據
    sox = fetch_yf_close("^SOX", start_str)
    taiex = fetch_yf_close("^TWII", start_str)
    vix = fetch_yf_close("^VIX", start_str)
    usdjpy = fetch_yf_close("JPY=X", start_str)
    us10y_raw = fetch_yf_close("^TNX", start_str)
    hyg = fetch_yf_close("HYG", start_str)
    ief = fetch_yf_close("IEF", start_str)
    wti = fetch_yf_close("CL=F", start_str)
    print("  ✔ Yahoo Finance 8 項市場數據抓取完成")

    # 2. 抓取 FRED 數據（SOFR/DFF 若超時自動切換 NY Fed 官方備援）
    sofr = fetch_fred_series("SOFR", start_str)
    if sofr.empty:
        print("  ↪ 切換 NY Fed 官方 API 抓取 SOFR...")
        sofr = fetch_nyfed_rate("secured/sofr", start_str)

    dff = fetch_fred_series("DFF", start_str)
    if dff.empty:
        print("  ↪ 切換 NY Fed 官方 API 抓取 EFFR (DFF)...")
        dff = fetch_nyfed_rate("unsecured/effr", start_str)

    walcl = fetch_fred_series("WALCL", start_str)
    tga = fetch_fred_series("WTREGEN", start_str)
    on_rrp = fetch_fred_series("RRPONTSYD", start_str)

    # 3. 以費半交易日為主軸對齊
    us_days = sox.index
    df = pd.DataFrame(index=us_days)
    df["SOX"] = sox
    df["TAIEX"] = taiex.reindex(us_days, method="ffill")
    df["VIX"] = vix.reindex(us_days, method="ffill")
    df["USDJPY"] = usdjpy.reindex(us_days, method="ffill")
    df["US10Y"] = (us10y_raw / 10.0 if us10y_raw.median() > 20 else us10y_raw).reindex(us_days, method="ffill")
    df["HYG_IEF"] = (hyg / ief).reindex(us_days, method="ffill")
    df["WTI"] = wti.reindex(us_days, method="ffill")

    df["SOFR"] = sofr.reindex(us_days, method="ffill") if not sofr.empty else np.nan
    df["DFF"] = dff.reindex(us_days, method="ffill") if not dff.empty else np.nan

    if not walcl.empty and not tga.empty:
        walcl_s = walcl.reindex(us_days, method="ffill")
        tga_s = tga.reindex(us_days, method="ffill")
        rrp_s = on_rrp.reindex(us_days, method="ffill").fillna(0.0) if not on_rrp.empty else pd.Series(0.0, index=us_days)

        walcl_b = walcl_s / 1000.0 if walcl_s.median() > 100000 else walcl_s
        tga_b = tga_s / 1000.0 if tga_s.median() > 10000 else tga_s
        rrp_b = rrp_s / 1000.0 if rrp_s.max() > 10000 else rrp_s
        df["NET_LIQ_B"] = walcl_b - tga_b - rrp_b
        print("  ✔ FRED 淨流動性數據抓取完成")
    else:
        df["NET_LIQ_B"] = np.nan
        print("  ⚠ FRED 淨流動性暫缺，先以市場即時指標運轉")

    # 4. 計算核心指標
    df["SOX_60MA"] = df["SOX"].rolling(60).mean()
    df["SOX_VS_60D"] = (df["SOX"] / df["SOX_60MA"] - 1.0) * 100.0
    df["SOX_5D_PCT"] = df["SOX"].pct_change(5) * 100.0

    df["HYG_IEF_60MA"] = df["HYG_IEF"].rolling(60).mean()
    df["HYG_IEF_VS_60D"] = (df["HYG_IEF"] / df["HYG_IEF_60MA"] - 1.0) * 100.0
    df["CREDIT_5D"] = -df["HYG_IEF"].pct_change(5) * 100.0

    df["JPY_5D_PCT"] = df["USDJPY"].pct_change(5) * 100.0
    df["US10Y_10D_BPS"] = df["US10Y"].diff(10) * 100.0
    df["NET_LIQ_20D_B"] = df["NET_LIQ_B"].diff(20)
    df["SOFR_DFF_BPS"] = (df["SOFR"] - df["DFF"]) * 100.0

    tw_1y_pk = taiex.rolling(252, min_periods=1).max()
    df["TW_DD"] = ((taiex / tw_1y_pk - 1.0) * 100.0).reindex(us_days, method="ffill")

    # 5. 判定每日「黃燈 Y1」與「紅燈 H2」（含 NaN 安全保護）
    net_liq_neg = (df["NET_LIQ_20D_B"] < 0).fillna(False)
    df["IS_Y1"] = (df["SOX_VS_60D"] < 0) & ((df["HYG_IEF_VS_60D"] < 0) | net_liq_neg)
    pipe_shock = (
        (df["JPY_5D_PCT"] <= -1.8) |
        (df["CREDIT_5D"] >= 1.2) |
        (df["US10Y_10D_BPS"] >= 25.0)
    )
    df["IS_H2_RAW"] = (
        df["IS_Y1"] &
        (df["SOX_5D_PCT"] <= -7.0) &
        pipe_shock &
        (df["TW_DD"] > -12.0) &
        (df["VIX"] < 30.0)
    )

    # 6. 擷取近 2 年視窗
    view = df.iloc[-DISPLAY_DAYS:].copy()
    view["SOX_NORM_PCT"] = (view["SOX"] / view["SOX"].iloc[0] - 1.0) * 100.0
    view["TW_NORM_PCT"] = (view["TAIEX"] / view["TAIEX"].iloc[0] - 1.0) * 100.0

    h2_dates = []
    last_pos = -999
    for idx_i in range(len(view)):
        if bool(view["IS_H2_RAW"].iloc[idx_i]) and (idx_i - last_pos >= 20):
            h2_dates.append(view.index[idx_i].strftime("%Y-%m-%d"))
            last_pos = idx_i

    # 7. 組裝狀態總結
    latest = view.iloc[-1]
    latest_us_date = view.index[-1].strftime("%Y-%m-%d")

    is_red_today = bool(latest["IS_H2_RAW"])
    is_yellow_today = bool(latest["IS_Y1"])

    if is_red_today:
        level = "RED"
        label_tw = "🔴 H2 紅燈狙擊"
        action_tw = "月選 Put 視窗開啟！請至兩層作戰室確認籌碼"
    elif is_yellow_today:
        level = "YELLOW"
        label_tw = "🟡 Y1 黃燈警戒"
        action_tw = "費半弱於季線＋總經偏緊，建議現貨減碼轉現金"
    else:
        level = "GREEN"
        label_tw = "🟢 總經綠燈正常"
        action_tw = "無系統性警報，多頭現貨依常態操作"

    active_pipes = []
    if latest["JPY_5D_PCT"] <= -1.8:
        active_pipes.append(f"日圓急升({latest['JPY_5D_PCT']:.1f}%)")
    if latest["CREDIT_5D"] >= 1.2:
        active_pipes.append(f"信用拋售({latest['CREDIT_5D']:.1f}%)")
    if latest["US10Y_10D_BPS"] >= 25.0:
        active_pipes.append(f"美債10Y飆(+{latest['US10Y_10D_BPS']:.0f}bp)")
    if pd.notna(latest["NET_LIQ_20D_B"]) and latest["NET_LIQ_20D_B"] < 0:
        active_pipes.append(f"淨流動抽水({latest['NET_LIQ_20D_B']:.0f}B)")

    sofr_val = latest["SOFR_DFF_BPS"]
    if latest["HYG_IEF_VS_60D"] < -2.0 and pd.notna(sofr_val) and sofr_val >= 8.0:
        crisis_note = "⚠️ 信用與拆款雙破警告（嚴防系統性潰敗，勿搶反彈）"
    elif latest["HYG_IEF_VS_60D"] < 0:
        crisis_note = "⚡ 企業信用偏弱觀察中（留意是否持續破底）"
    else:
        crisis_note = "🛡️ 企業信用正常（未見 2008 級連鎖倒債跡象）"

    days_since_red = None
    last_red_date = h2_dates[-1] if h2_dates else None
    if last_red_date:
        last_red_pos = view.index.get_loc(pd.to_datetime(last_red_date))
        days_since_red = (len(view) - 1) - last_red_pos

    status_payload = {
        "updated_tw": now_tw.strftime("%Y-%m-%d %H:%M"),
        "us_close_date": latest_us_date,
        "level": level,
        "label_tw": label_tw,
        "action_tw": action_tw,
        "crisis_note": crisis_note,
        "summary_line": (
            f"費半5日 {latest['SOX_5D_PCT']:+.1f}% ｜ "
            f"台股距高點 {latest['TW_DD']:.1f}% ｜ "
            f"VIX {latest['VIX']:.1f}"
        ),
        "active_pipes": active_pipes if active_pipes else ["水管平穩"],
        "last_red_date": last_red_date,
        "days_since_red": days_since_red,
        "metrics": {
            "sox_close": safe_round(latest["SOX"], 2),
            "sox_5d_pct": safe_round(latest["SOX_5D_PCT"], 2),
            "sox_vs_60d": safe_round(latest["SOX_VS_60D"], 2),
            "taiex_close": safe_round(latest["TAIEX"], 0),
            "taiex_dd": safe_round(latest["TW_DD"], 2),
            "vix": safe_round(latest["VIX"], 2),
            "hyg_ief_vs_60d": safe_round(latest["HYG_IEF_VS_60D"], 2),
            "credit_5d": safe_round(latest["CREDIT_5D"], 2),
            "usdjpy": safe_round(latest["USDJPY"], 2),
            "jpy_5d_pct": safe_round(latest["JPY_5D_PCT"], 2),
            "us10y": safe_round(latest["US10Y"], 2),
            "us10y_10d_bps": safe_round(latest["US10Y_10D_BPS"], 1),
            "net_liq_20d_b": safe_round(latest["NET_LIQ_20D_B"], 1),
            "sofr_dff_bps": safe_round(latest["SOFR_DFF_BPS"], 1),
            "wti_oil": safe_round(latest["WTI"], 2),
        },
    }

    data_payload = {
        "status": status_payload,
        "dates": [d.strftime("%Y-%m-%d") for d in view.index],
        "y1_flags": [bool(x) for x in view["IS_Y1"]],
        "h2_trigger_dates": h2_dates,
        "series": {
            "sox_norm_pct": to_json_list(view["SOX_NORM_PCT"], 2),
            "tw_norm_pct": to_json_list(view["TW_NORM_PCT"], 2),
            "hyg_ief_vs_60d": to_json_list(view["HYG_IEF_VS_60D"], 2),
            "jpy_5d_pct": to_json_list(view["JPY_5D_PCT"], 2),
            "us10y_10d_bps": to_json_list(view["US10Y_10D_BPS"], 1),
            "net_liq_20d_b": to_json_list(view["NET_LIQ_20D_B"], 1),
            "sofr_dff_bps": to_json_list(view["SOFR_DFF_BPS"], 1),
            "wti_oil": to_json_list(view["WTI"], 2),
        },
    }

    with open("macro_status.json", "w", encoding="utf-8") as f:
        json.dump(status_payload, f, ensure_ascii=False, indent=2, allow_nan=False)

    with open("macro_data.json", "w", encoding="utf-8") as f:
        json.dump(data_payload, f, ensure_ascii=False, allow_nan=False)

    print(f"✔ 更新完成！美股基準日: {latest_us_date} | 今日燈號: {label_tw} | {status_payload['summary_line']}")


if __name__ == "__main__":
    main()
