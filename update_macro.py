# ==============================================================================
# 【目的】Project 2 完全體核心引擎 (含 10Y-3M 雙備援 + H2/A3 分流 + S3/B1 費半雙向鏡像)
# 【用途】每日由 GitHub Actions 執行，產出 macro_data.json 與 macro_status.json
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
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_str}"
    try:
        res = subprocess.run(
            ["curl", "-fsSL", "--http1.1", "--max-time", "15", "-A", BROWSER_UA, url],
            capture_output=True, text=True, check=True
        )
        df = pd.read_csv(io.StringIO(res.stdout))
        df.columns = ["Date", series_id]
        df["Date"] = pd.to_datetime(df["Date"])
        df[series_id] = pd.to_numeric(df[series_id], errors="coerce")
        s = df.dropna().set_index("Date")[series_id]
        if len(s) > 0:
            return s
    except Exception:
        pass
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=20)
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


def fetch_nyfed_soma(start_str: str) -> pd.Series:
    url = "https://markets.newyorkfed.org/api/soma/summary.json"
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=25)
        resp.raise_for_status()
        rows = resp.json().get("soma", {}).get("summary", [])
        if not rows:
            return pd.Series(dtype=float)
        df = pd.DataFrame(rows)
        df["Date"] = pd.to_datetime(df["asOfDate"])
        df["val"] = pd.to_numeric(df["total"], errors="coerce")
        s = df.dropna(subset=["val"]).set_index("Date")["val"].sort_index()
        return s[s.index >= pd.to_datetime(start_str)]
    except Exception as e:
        print(f"  [WARN] NY Fed SOMA API 失敗: {e}")
        return pd.Series(dtype=float)


def fetch_nyfed_onrrp(start_str: str) -> pd.Series:
    url = f"https://markets.newyorkfed.org/api/rp/reverserepo/propositions/search.json?startDate={start_str}"
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=25)
        resp.raise_for_status()
        ops = resp.json().get("repo", {}).get("operations", [])
        if not ops:
            return pd.Series(dtype=float)
        records = []
        for op in ops:
            op_type = str(op.get("operationType", "")).lower()
            term = str(op.get("term", "")).lower()
            if "reverse" in op_type and (term == "" or "overnight" in term):
                amt = pd.to_numeric(op.get("totalAmtAccepted"), errors="coerce")
                dt = pd.to_datetime(op.get("operationDate"), errors="coerce")
                if pd.notna(amt) and pd.notna(dt):
                    records.append((dt, float(amt)))
        if not records:
            return pd.Series(dtype=float)
        return pd.DataFrame(records, columns=["Date", "val"]).groupby("Date")["val"].sum().sort_index()
    except Exception as e:
        print(f"  [WARN] NY Fed ON RRP API 失敗: {e}")
        return pd.Series(dtype=float)


def fetch_treasury_tga(start_str: str) -> pd.Series:
    url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
        f"v1/accounting/dts/operating_cash_balance?filter=record_date:gte:{start_str}&page[size]=5000"
    )
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=30)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if not data:
            return pd.Series(dtype=float)
        records = []
        for row in data:
            acc = str(row.get("account_type", ""))
            if "TGA" in acc or "Federal Reserve Account" in acc:
                if "Opening" in acc and "Closing" not in acc:
                    continue
                val = pd.to_numeric(row.get("close_today_bal"), errors="coerce")
                if pd.isna(val):
                    val = pd.to_numeric(row.get("open_today_bal"), errors="coerce")
                dt = pd.to_datetime(row.get("record_date"), errors="coerce")
                if pd.notna(val) and pd.notna(dt) and val > 0:
                    records.append((dt, float(val)))
        if not records:
            return pd.Series(dtype=float)
        return pd.DataFrame(records, columns=["Date", "val"]).groupby("Date")["val"].last().sort_index()
    except Exception as e:
        print(f"  [WARN] 美國財政部 TGA API 失敗: {e}")
        return pd.Series(dtype=float)


def to_billions(s: pd.Series, name: str) -> pd.Series:
    med = s.dropna().median()
    if pd.isna(med) or med == 0:
        return s
    if med > 1e8:
        out = s / 1e9
    elif med > 1e4:
        out = s / 1e3
    else:
        out = s
    print(f"    • {name} 轉換十億美元完成 (中位數={out.median():.1f} B)")
    return out


def safe_round(val, decimals: int = 2):
    if val is None or pd.isna(val):
        return None
    return round(float(val), decimals)


def to_json_list(series: pd.Series, decimals: int = 2) -> list:
    return [None if pd.isna(v) else round(float(v), decimals) for v in series]


def collect_cooldown_dates(view_index: pd.DatetimeIndex, flag_series: pd.Series, cooldown: int = 20) -> list:
    dates = []
    last_pos = -999
    for idx_i in range(len(view_index)):
        if bool(flag_series.iloc[idx_i]) and (idx_i - last_pos >= cooldown):
            dates.append(view_index[idx_i].strftime("%Y-%m-%d"))
            last_pos = idx_i
    return dates


def main():
    now_tw = datetime.now(TW_TZ)
    start_str = (now_tw - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    print(f"[{now_tw.strftime('%Y-%m-%d %H:%M TW')}] 開始更新 Project 2 完全體數據 (起點: {start_str})...")

    # 1. Yahoo Finance 市場數據
    sox = fetch_yf_close("^SOX", start_str)
    taiex = fetch_yf_close("^TWII", start_str)
    vix = fetch_yf_close("^VIX", start_str)
    usdjpy = fetch_yf_close("JPY=X", start_str)
    us10y_raw = fetch_yf_close("^TNX", start_str)
    us3m_raw = fetch_yf_close("^IRX", start_str)
    hyg = fetch_yf_close("HYG", start_str)
    ief = fetch_yf_close("IEF", start_str)
    wti = fetch_yf_close("CL=F", start_str)
    print("  ✔ Yahoo Finance 9 項市場數據完成")

    # 2. SOFR & DFF & T10Y3M
    sofr = fetch_fred_series("SOFR", start_str)
    if sofr.empty:
        sofr = fetch_nyfed_rate("secured/sofr", start_str)
    dff = fetch_fred_series("DFF", start_str)
    if dff.empty:
        dff = fetch_nyfed_rate("unsecured/effr", start_str)
    t10y3m_fred = fetch_fred_series("T10Y3M", start_str)

    # 3. 美元淨流動性三水庫
    walcl = fetch_fred_series("WALCL", start_str)
    fed_src = "FRED WALCL"
    if walcl.empty:
        walcl = fetch_nyfed_soma(start_str)
        fed_src = "NY Fed SOMA"

    tga = fetch_treasury_tga(start_str)
    tga_src = "US Treasury Official API"
    if tga.empty:
        tga = fetch_fred_series("WTREGEN", start_str)
        tga_src = "FRED WTREGEN"

    on_rrp = fetch_nyfed_onrrp(start_str)
    if on_rrp.empty:
        on_rrp = fetch_fred_series("RRPONTSYD", start_str)

    # 4. 以費半交易日為主軸對齊
    us_days = sox.index
    df = pd.DataFrame(index=us_days)
    df["SOX"] = sox
    df["TAIEX"] = taiex.reindex(us_days, method="ffill")
    df["VIX"] = vix.reindex(us_days, method="ffill")
    df["USDJPY"] = usdjpy.reindex(us_days, method="ffill")
    df["US10Y"] = (us10y_raw / 10.0 if us10y_raw.median() > 20 else us10y_raw).reindex(us_days, method="ffill")
    df["US3M"] = (us3m_raw / 10.0 if us3m_raw.median() > 20 else us3m_raw).reindex(us_days, method="ffill")
    df["HYG_IEF"] = (hyg / ief).reindex(us_days, method="ffill")
    df["WTI"] = wti.reindex(us_days, method="ffill")

    if not t10y3m_fred.empty:
        df["T10Y3M"] = t10y3m_fred.reindex(us_days, method="ffill")
        print("  ✔ 10Y-3M 利差使用 FRED T10Y3M")
    else:
        df["T10Y3M"] = df["US10Y"] - df["US3M"]
        print("  ✔ 10Y-3M 利差使用 Yahoo Finance (^TNX - ^IRX) 備援")

    df["SOFR"] = sofr.reindex(us_days, method="ffill") if not sofr.empty else np.nan
    df["DFF"] = dff.reindex(us_days, method="ffill") if not dff.empty else np.nan

    if not walcl.empty and not tga.empty:
        walcl_b = to_billions(walcl.reindex(us_days, method="ffill"), fed_src)
        tga_b = to_billions(tga.reindex(us_days, method="ffill"), tga_src)
        rrp_b = to_billions(on_rrp.reindex(us_days, method="ffill").fillna(0.0), "ON RRP") if not on_rrp.empty else pd.Series(0.0, index=us_days)
        df["NET_LIQ_B"] = walcl_b - tga_b - rrp_b
        print(f"  ✔ 美元淨流動性建構完成 ({fed_src} - {tga_src} - ON RRP)")
    else:
        df["NET_LIQ_B"] = np.nan

    # 5. 核心與 ROC 指標計算
    df["SOX_60MA"] = df["SOX"].rolling(60).mean()
    df["SOX_VS_60D"] = (df["SOX"] / df["SOX_60MA"] - 1.0) * 100.0
    df["SOX_5D_PCT"] = df["SOX"].pct_change(5) * 100.0
    df["SOX_10D_PCT"] = df["SOX"].pct_change(10) * 100.0
    df["SOX_40D_PCT"] = df["SOX"].pct_change(40) * 100.0
    df["SOX_40D_RECENT_MAX"] = df["SOX_40D_PCT"].rolling(30).max()

    df["HYG_IEF_60MA"] = df["HYG_IEF"].rolling(60).mean()
    df["HYG_IEF_VS_60D"] = (df["HYG_IEF"] / df["HYG_IEF_60MA"] - 1.0) * 100.0
    df["CREDIT_5D"] = -df["HYG_IEF"].pct_change(5) * 100.0

    df["JPY_5D_PCT"] = df["USDJPY"].pct_change(5) * 100.0
    df["US10Y_10D_BPS"] = df["US10Y"].diff(10) * 100.0
    df["NET_LIQ_20D_B"] = df["NET_LIQ_B"].diff(20)
    df["SOFR_DFF_BPS"] = (df["SOFR"] - df["DFF"]) * 100.0

    tw_1y_pk = taiex.rolling(252, min_periods=1).max()
    df["TW_DD"] = ((taiex / tw_1y_pk - 1.0) * 100.0).reindex(us_days, method="ffill")
    df["TW_5D_PCT"] = (taiex.pct_change(5) * 100.0).reindex(us_days, method="ffill")
    df["TW_10D_PCT"] = (taiex.pct_change(10) * 100.0).reindex(us_days, method="ffill")
    df["SCISSOR_5D"] = df["SOX_5D_PCT"] - df["TW_5D_PCT"]
    df["SCISSOR_10D"] = df["SOX_10D_PCT"] - df["TW_10D_PCT"]

    # 6. 六大燈號判定（原有 Y1/H2/A3/C3 + 新增 S3 空方鏡像 & B1 綠燈領漲）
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

    macro_mild_stress = (
        (df["HYG_IEF_VS_60D"] < 0) |
        (df["CREDIT_5D"] >= 1.0) |
        (df["US10Y_10D_BPS"] >= 20.0) |
        (df["JPY_5D_PCT"] <= -1.5)
    )
    df["IS_A3_RAW"] = (
        (df["SOX_40D_RECENT_MAX"] >= 35.0) &
        (df["SOX_10D_PCT"] <= -7.0) &
        (df["TW_DD"] > -12.0) &
        (df["VIX"] < 30.0) &
        macro_mild_stress
    )

    # S3 費半領跌（C3 完美空方鏡像：不綁 Y1/水管，防追空濾網 VIX<30 & 距高點>-12%）
    df["IS_S3_RAW"] = (
        (df["SOX_10D_PCT"] <= -10.0) &
        (df["SCISSOR_10D"] <= -5.0) &
        (df["TW_DD"] > -12.0) &
        (df["VIX"] < 30.0)
    )

    df["IS_RED_ANY"] = df["IS_H2_RAW"] | df["IS_A3_RAW"]

    df["IS_C3_RAW"] = (
        (~df["IS_Y1"]) &
        (df["VIX"] < 25.0) &
        (df["SOX_10D_PCT"] >= 10.0) &
        (df["SCISSOR_10D"] >= 5.0)
    )

    # B1 綠燈領漲（輕快版 C3：2026 實證 8 戰 8 勝，嚴格綁定非 Y1 黃燈）
    df["IS_B1_RAW"] = (
        (~df["IS_Y1"]) &
        (df["VIX"] < 25.0) &
        (df["SOX_5D_PCT"] >= 5.0) &
        (df["SCISSOR_5D"] >= 3.0)
    )

    # 7. 擷取近 2 年視窗
    view = df.iloc[-DISPLAY_DAYS:].copy()
    view["SOX_NORM_PCT"] = (view["SOX"] / view["SOX"].iloc[0] - 1.0) * 100.0
    view["TW_NORM_PCT"] = (view["TAIEX"] / view["TAIEX"].iloc[0] - 1.0) * 100.0

    red_dates = collect_cooldown_dates(view.index, view["IS_RED_ANY"], cooldown=20)
    h2_only_dates = collect_cooldown_dates(view.index, view["IS_H2_RAW"], cooldown=20)
    a3_dates = collect_cooldown_dates(view.index, view["IS_A3_RAW"] & (~view["IS_H2_RAW"]), cooldown=20)
    s3_dates = collect_cooldown_dates(view.index, view["IS_S3_RAW"], cooldown=15)
    c3_dates = collect_cooldown_dates(view.index, view["IS_C3_RAW"], cooldown=20)
    b1_dates = collect_cooldown_dates(view.index, view["IS_B1_RAW"] & (~view["IS_C3_RAW"]), cooldown=15)

    latest = view.iloc[-1]
    latest_us_date = view.index[-1].strftime("%Y-%m-%d")

    is_h2_today = bool(latest["IS_H2_RAW"])
    is_a3_today = bool(latest["IS_A3_RAW"])
    is_s3_today = bool(latest["IS_S3_RAW"])
    is_y1_today = bool(latest["IS_Y1"])
    is_c3_today = bool(latest["IS_C3_RAW"])
    is_b1_today = bool(latest["IS_B1_RAW"])

    red_subtype = None
    bull_subtype = None
    if is_h2_today:
        level, red_subtype, label_tw = "RED", "H2", "🔴 H2 紅燈狙擊"
        action_tw = "月選 Buy Put 視窗開啟！請點右上角進入「月選兩層作戰室」"
    elif is_a3_today:
        level, red_subtype, label_tw = "RED", "A3", "🟠 A3 過熱熄火"
        action_tw = "費半急飆後熄火＋總經偏緊，提防補跌！請至月選作戰室確認 Put"
    elif is_s3_today:
        level, red_subtype, label_tw = "RED", "S3", "🟣 S3 費半領跌狙擊"
        action_tw = "費半10日領跌台股 ≥5% 且 IV 尚低，請至月選作戰室布局 Buy Put"
    elif is_y1_today:
        level, label_tw = "YELLOW", "🟡 Y1 黃燈警戒"
        action_tw = "費半弱於季線＋總經偏緊，建議現貨減碼轉現金（禁逆勢買 Call）"
    elif is_c3_today:
        level, bull_subtype, label_tw = "BULL_C3", "C3", "🚀 C3 費半噴射追多"
        action_tw = "綠燈下費半強噴領先台股 (20年78%勝率)，請至月選作戰室買 Call"
    elif is_b1_today:
        level, bull_subtype, label_tw = "BULL_C3", "B1", "💎 B1 綠燈領漲追多"
        action_tw = "綠燈下費半5日領漲台股 ≥3% (2026全勝模型)，留意月選 Buy Call"
    else:
        level, label_tw = "GREEN", "🟢 總經綠燈正常"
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
    if is_s3_today:
        active_pipes.append(f"費半領跌{latest['SCISSOR_10D']:.1f}%")
    if is_c3_today or is_b1_today:
        active_pipes.append(f"費半領漲+{latest['SCISSOR_10D']:.1f}%")

    sofr_val = latest["SOFR_DFF_BPS"]
    if latest["HYG_IEF_VS_60D"] < -2.0 and pd.notna(sofr_val) and sofr_val >= 8.0:
        crisis_note = "⚠️ 信用與拆款雙破警告（嚴防系統性潰敗，勿搶反彈）"
    elif latest["HYG_IEF_VS_60D"] < 0:
        crisis_note = "⚡ 企業信用偏弱觀察中（留意是否持續破底）"
    else:
        crisis_note = "🛡️ 企業信用正常（未見 2008 級連鎖倒債跡象）"

    all_bear_dates = sorted(set(red_dates) | set(s3_dates))
    last_red_date = all_bear_dates[-1] if all_bear_dates else None
    days_since_red = (len(view) - 1 - view.index.get_loc(pd.to_datetime(last_red_date))) if last_red_date else None

    all_bull_dates = sorted(set(c3_dates) | set(b1_dates))
    last_c3_date = all_bull_dates[-1] if all_bull_dates else None
    days_since_c3 = (len(view) - 1 - view.index.get_loc(pd.to_datetime(last_c3_date))) if last_c3_date else None

    status_payload = {
        "updated_tw": now_tw.strftime("%Y-%m-%d %H:%M"),
        "us_close_date": latest_us_date,
        "level": level,
        "red_subtype": red_subtype,
        "bull_subtype": bull_subtype,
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
        "last_c3_date": last_c3_date,
        "days_since_c3": days_since_c3,
        "metrics": {
            "sox_close": safe_round(latest["SOX"], 2),
            "sox_5d_pct": safe_round(latest["SOX_5D_PCT"], 2),
            "sox_10d_pct": safe_round(latest["SOX_10D_PCT"], 2),
            "sox_vs_60d": safe_round(latest["SOX_VS_60D"], 2),
            "taiex_close": safe_round(latest["TAIEX"], 0),
            "taiex_dd": safe_round(latest["TW_DD"], 2),
            "scissor_5d": safe_round(latest["SCISSOR_5D"], 2),
            "scissor_10d": safe_round(latest["SCISSOR_10D"], 2),
            "vix": safe_round(latest["VIX"], 2),
            "hyg_ief_vs_60d": safe_round(latest["HYG_IEF_VS_60D"], 2),
            "credit_5d": safe_round(latest["CREDIT_5D"], 2),
            "usdjpy": safe_round(latest["USDJPY"], 2),
            "jpy_5d_pct": safe_round(latest["JPY_5D_PCT"], 2),
            "us10y": safe_round(latest["US10Y"], 2),
            "us10y_10d_bps": safe_round(latest["US10Y_10D_BPS"], 1),
            "net_liq_20d_b": safe_round(latest["NET_LIQ_20D_B"], 1),
            "sofr_dff_bps": safe_round(latest["SOFR_DFF_BPS"], 1),
            "t10y3m": safe_round(latest["T10Y3M"], 2),
            "wti_oil": safe_round(latest["WTI"], 2),
        },
    }

    data_payload = {
        "status": status_payload,
        "dates": [d.strftime("%Y-%m-%d") for d in view.index],
        "y1_flags": [bool(x) for x in view["IS_Y1"]],
        "h2_trigger_dates": red_dates,
        "h2_only_dates": h2_only_dates,
        "a3_trigger_dates": a3_dates,
        "s3_trigger_dates": s3_dates,
        "c3_trigger_dates": c3_dates,
        "b1_trigger_dates": b1_dates,
        "series": {
            "sox_raw": to_json_list(view["SOX"], 1),
            "tw_raw": to_json_list(view["TAIEX"], 0),
            "sox_norm_pct": to_json_list(view["SOX_NORM_PCT"], 2),
            "tw_norm_pct": to_json_list(view["TW_NORM_PCT"], 2),
            "hyg_ief_vs_60d": to_json_list(view["HYG_IEF_VS_60D"], 2),
            "usdjpy_raw": to_json_list(view["USDJPY"], 2),
            "jpy_5d_pct": to_json_list(view["JPY_5D_PCT"], 2),
            "us10y_raw": to_json_list(view["US10Y"], 2),
            "us10y_10d_bps": to_json_list(view["US10Y_10D_BPS"], 1),
            "net_liq_20d_b": to_json_list(view["NET_LIQ_20D_B"], 1),
            "sofr_dff_bps": to_json_list(view["SOFR_DFF_BPS"], 1),
            "t10y3m": to_json_list(view["T10Y3M"], 2),
            "wti_oil": to_json_list(view["WTI"], 2),
        },
    }

    with open("macro_status.json", "w", encoding="utf-8") as f:
        json.dump(status_payload, f, ensure_ascii=False, indent=2, allow_nan=False)

    with open("macro_data.json", "w", encoding="utf-8") as f:
        json.dump(data_payload, f, ensure_ascii=False, indent=2, allow_nan=False)

    print(f"✔ 更新完成！{latest_us_date} | {label_tw} | H2={len(h2_only_dates)} A3={len(a3_dates)} S3={len(s3_dates)} C3={len(c3_dates)} B1={len(b1_dates)}")


if __name__ == "__main__":
    main()
