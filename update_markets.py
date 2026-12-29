"""
【目的】Project 2 第三層「全球市場趨勢、台灣央行 M1B×M2 雙向指標與 8 檔領頭羊」資料更新程式
【用途】
1. 抓取 14 檔固定標的 (6 股市 + 4 商品含 ^TRCCRB/BDRY + 4 宏觀風險含 ^MOVE) 之近 2 年日線。
2. 雙源融合（央行 API EF15M01 ＋ 最新新聞稿 lp-302-1.html）抓取近 10 年「M1B × M2 日平均年增率」。
3. 判定台灣活水雙向實證訊號：≦1% 危機(月選深價外Put窗) / R5 死叉連2月拐頭(100%勝率) / R1 低檔拐頭(94%勝率) / ≦3% 預警。
4. 抓取 8 檔預設全球領頭羊＋高階封測設備備援數據，輸出至 macro_markets.json。
"""

import html as html_lib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

TW_TZ = timezone(timedelta(hours=8))
OUTPUT_FILE = "macro_markets.json"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
TIMEOUT = 20

FIXED_SPECS = [
    # D 類：全球股市指標 (6)
    {"id": "sp500", "group": "D", "label": "S&P 500 指數", "symbol": "^GSPC", "color": "#38bdf8", "decimals": 1},
    {"id": "nasdaq", "group": "D", "label": "納斯達克指數", "symbol": "^IXIC", "color": "#60a5fa", "decimals": 1},
    {"id": "russell2000", "group": "D", "label": "羅素 2000（景氣先行指標）", "symbol": "^RUT", "color": "#a78bfa", "decimals": 1},
    {"id": "nikkei225", "group": "D", "label": "日經 225 指數", "symbol": "^N225", "color": "#f472b6", "decimals": 0},
    {"id": "kospi", "group": "D", "label": "韓國 KOSPI 指數", "symbol": "^KS11", "color": "#fb7185", "decimals": 1},
    {"id": "dax", "group": "D", "label": "德國 DAX 指數（歐股代表）", "symbol": "^GDAXI", "color": "#818cf8", "decimals": 0},
    # E 類：商品與通膨溫度計 (4)
    {"id": "gold", "group": "E", "label": "黃金期貨 (Gold)", "symbol": "GC=F", "color": "#facc15", "decimals": 1},
    {"id": "copper", "group": "E", "label": "紐約期銅 (Copper)", "symbol": "HG=F", "color": "#fb923c", "decimals": 2},
    {"id": "crb", "group": "E", "label": "CRB 原物料原指數", "symbol": "^TRCCRB", "color": "#34d399", "decimals": 2},
    {"id": "bdi", "group": "E", "label": "BDI 乾散貨代理 (BDRY)", "symbol": "BDRY", "color": "#2dd4bf", "decimals": 2},
    # F 類：美元流動性與市場恐慌 (4 + 台灣央行 M1B×M2 獨立全寬卡片)
    {"id": "dxy", "group": "F", "label": "美元指數 (DXY)", "symbol": "DX-Y.NYB", "color": "#4ade80", "decimals": 2},
    {"id": "btc", "group": "F", "label": "比特幣 (BTC 風險情緒)", "symbol": "BTC-USD", "color": "#f59e0b", "decimals": 0},
    {"id": "us10y_trend", "group": "F", "label": "美國 10 年期公債殖利率", "symbol": "^TNX", "color": "#ef4444", "decimals": 2, "invert_alert": True},
    {"id": "move", "group": "F", "label": "美債恐慌指數 (MOVE)", "symbol": "^MOVE", "color": "#e879f9", "decimals": 2, "invert_alert": True},
]

DEFAULT_STOCKS = [
    "NVDA",     # AI GPU 領頭羊
    "ASML",     # 微影曝光設備龍頭
    "TSM",      # 台積電 ADR
    "8035.T",   # 東京威力科創 (日本設備龍頭)
    "ASX",      # 日月光投控 ADR (全球第一大封測廠)
    "6857.T",   # 愛德萬測試 Advantest (AI/HBM 高階測試機台龍頭)
    "BESI.AS",  # BE Semiconductor (混合鍵合 Hybrid Bonding 先進封裝設備龍頭)
    "ONTO",     # Onto Innovation (CoWoS/2.5D 先進封裝檢測與量測龍頭)
]


def safe_get(url, timeout=TIMEOUT):
    try:
        return requests.get(url, headers=HEADERS, timeout=timeout)
    except requests.exceptions.SSLError:
        return requests.get(url, headers=HEADERS, timeout=timeout, verify=False)


def fetch_yahoo_series(symbol):
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{symbol}?range=2y&interval=1d"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                continue
            result = resp.json().get("chart", {}).get("result")
            if not result:
                continue
            meta = result[0].get("meta", {})
            ts_list = result[0].get("timestamp", [])
            raw_closes = result[0]["indicators"]["quote"][0].get("close", [])
            dates, closes = [], []
            for t, c in zip(ts_list, raw_closes):
                if c is not None:
                    dates.append(datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"))
                    closes.append(round(float(c), 4))
            if len(closes) < 2:
                continue

            ma60 = [
                round(sum(closes[i - 59 : i + 1]) / 60.0, 4) if i >= 59 else None
                for i in range(len(closes))
            ]
            last_c = closes[-1]
            prev_c = closes[-2]
            chg_1d = round((last_c - prev_c) / prev_c * 100.0, 2) if prev_c else 0.0
            last_ma60 = ma60[-1]
            vs_ma60 = round((last_c - last_ma60) / last_ma60 * 100.0, 2) if last_ma60 else None

            return {
                "symbol": meta.get("symbol", symbol),
                "name": meta.get("shortName") or meta.get("longName") or symbol,
                "currency": meta.get("currency", ""),
                "last_date": dates[-1],
                "last_close": last_c,
                "chg_1d_pct": chg_1d,
                "last_ma60": last_ma60,
                "vs_ma60_pct": vs_ma60,
                "dates": dates,
                "closes": closes,
                "ma60": ma60,
            }
        except Exception as e:
            print(f"[警告] {symbol} ({host}) 失敗: {e}")
    return None


def strip_html(raw_html):
    txt = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", raw_html, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def fetch_tw_money_supply():
    """
    雙源融合取得台灣央行 M1B & M2 日平均年增率（近 10 年 / 120 個月）：
    1. 官方統計 API EF15M01 作為完整歷史基底
    2. 央行新聞稿列表 lp-302-1.html 搶先補齊每月 23~25 日發布、尚未入庫 API 的最新一月
    """
    try:
        r_api = safe_get("https://cpx.cbc.gov.tw/API/DataAPI/Get?FileName=EF15M01", timeout=25)
        r_api.raise_for_status()
        js = r_api.json()
        t1 = js["data"]["structure"]["Table1"]
        datasets = js["data"]["dataSets"]

        m1b_idx = next(i for i, x in enumerate(t1) if "Ｍ１Ｂ" in x["data"] or "M1B" in x["data"].upper())
        m2_idx = next(i for i, x in enumerate(t1) if "Ｍ２" in x["data"] or "M2" in x["data"].upper())
        m1b_col = 1 + m1b_idx * 2 + 1
        m2_col = 1 + m2_idx * 2 + 1

        monthly_map = {}
        for row in datasets:
            m = re.match(r"^(\d{4})M(\d{2})$", str(row[0]).strip())
            if not m:
                continue
            ym = f"{m.group(1)}-{m.group(2)}"
            v1 = row[m1b_col]
            v2 = row[m2_col]
            if v1 not in ("-", "", None) and v2 not in ("-", "", None):
                monthly_map[ym] = (round(float(v1), 2), round(float(v2), 2))

        if not monthly_map:
            raise ValueError("EF15M01 未解析到任何有效月資料")

        latest_api_ym = max(monthly_map.keys())
        source_note = "央行官方 API (EF15M01)"

        try:
            r_lp = safe_get("https://www.cbc.gov.tw/tw/lp-302-1.html", timeout=20)
            if r_lp.status_code == 200:
                anchors = re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', r_lp.text, re.I)
                for href, inner in anchors:
                    title = strip_html(inner)
                    mt = re.match(r"^(\d{2,3})年(\d{1,2})月金融情況", title)
                    if mt:
                        ad_year = int(mt.group(1)) + 1911
                        ym_news = f"{ad_year:04d}-{int(mt.group(2)):02d}"
                        if ym_news > latest_api_ym:
                            news_url = urljoin("https://www.cbc.gov.tw", href)
                            rn = safe_get(news_url, timeout=20)
                            if rn.status_code == 200:
                                body = strip_html(rn.text)
                                mv = re.search(
                                    r"M1B及M2年增率[^%]*?(?:為|至|達)\s*([-+]?\d+\.\d+)%\s*及\s*([-+]?\d+\.\d+)%",
                                    body,
                                )
                                if mv:
                                    m1b_n = round(float(mv.group(1)), 2)
                                    m2_n = round(float(mv.group(2)), 2)
                                    monthly_map[ym_news] = (m1b_n, m2_n)
                                    source_note = f"央行 API + 新聞稿即時補齊 ({title})"
                        break
        except Exception as e_news:
            print(f"  [提示] 央行新聞稿補齊檢查略過: {e_news}")

        sorted_yms = sorted(monthly_map.keys())[-120:]  # 近 10 年 (120 個月)
        m1b_vals = [monthly_map[ym][0] for ym in sorted_yms]
        m2_vals = [monthly_map[ym][1] for ym in sorted_yms]
        spreads = [round(a - b, 2) for a, b in zip(m1b_vals, m2_vals)]

        latest_ym = sorted_yms[-1]
        latest_m1b = m1b_vals[-1]
        latest_m2 = m2_vals[-1]
        latest_spread = spreads[-1]
        prev_m1b = m1b_vals[-2] if len(m1b_vals) >= 2 else None
        chg_1m = round(latest_m1b - prev_m1b, 2) if prev_m1b is not None else None

        is_crash_alert = latest_m1b <= 1.0
        is_warn_3pct = (not is_crash_alert) and (latest_m1b <= 3.0)
        is_turn_up_2m = (
            len(m1b_vals) >= 3
            and m1b_vals[-1] > m1b_vals[-2] > m1b_vals[-3]
        )
        # R5：死叉中連2月拐頭向上 + 剪刀差收斂 (1997~2026 實證 12M 100% 勝率)
        is_r5_buy = (
            latest_spread < 0
            and is_turn_up_2m
            and len(spreads) >= 2
            and spreads[-1] > spreads[-2]
        )
        # R1：低檔(<8%)連2月拐頭向上 (1997~2026 實證 12M 94% 勝率)
        is_r1_buy = (
            (not is_r5_buy)
            and is_turn_up_2m
            and len(m1b_vals) >= 3
            and m1b_vals[-3] < 8.0
        )
        is_golden = latest_spread > 0

        # 優先級：<=1% 危機獵殺 > R5 抄底(100%勝率) > R1 抄底(94%勝率) > <=3% 預警 > 黃金交叉 > 死亡交叉
        if is_crash_alert:
            signal_badge = "🔴 跌破 1% 危機警戒（月選深價外 Put 獵殺窗）"
            signal_level = "alert"
        elif is_r5_buy:
            signal_badge = "🚀 R5 死叉拐頭抄底 (12M實證100%勝率)"
            signal_level = "bull"
        elif is_r1_buy:
            signal_badge = "🚀 R1 低檔連2月拐頭 (12M實證94%勝率)"
            signal_level = "bull"
        elif is_warn_3pct:
            signal_badge = "🟠 跌破 3% 黃線預警（留意深價外 Put 機會）"
            signal_level = "warn3"
        elif is_golden:
            signal_badge = "🟢 黃金交叉 (M1B > M2)"
            signal_level = "ok"
        else:
            signal_badge = "🟡 死亡交叉 (活水偏緊)"
            signal_level = "warn"

        print(
            f"  [央行活水] {latest_ym} | M1B={latest_m1b:.2f}% M2={latest_m2:.2f}% "
            f"差值={latest_spread:+.2f}% | {signal_badge} | 來源={source_note}"
        )
        return {
            "dates": sorted_yms,
            "m1b": m1b_vals,
            "m2": m2_vals,
            "spread": spreads,
            "latest_month": latest_ym,
            "latest_m1b": latest_m1b,
            "latest_m2": latest_m2,
            "latest_spread": latest_spread,
            "chg_1m": chg_1m,
            "is_crash_alert": is_crash_alert,
            "is_warn_3pct": is_warn_3pct,
            "is_r5_buy": is_r5_buy,
            "is_turn_up_2m": is_r5_buy or is_r1_buy,
            "is_golden": is_golden,
            "signal_badge": signal_badge,
            "signal_level": signal_level,
            "source_note": source_note,
        }
    except Exception as e:
        print(f"  [警告] 台灣央行 M1B/M2 抓取失敗: {e}")
        return None


def load_previous_tw_money_supply():
    if not os.path.exists(OUTPUT_FILE):
        return None
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            old = json.load(f)
        return old.get("tw_money_supply")
    except Exception:
        return None


def main():
    now_tw = datetime.now(TW_TZ)
    print(f"開始更新全球趨勢與指標 ({now_tw.strftime('%Y-%m-%d %H:%M')} TW)...")

    fixed_items = []
    for spec in FIXED_SPECS:
        series = fetch_yahoo_series(spec["symbol"])
        if series:
            fixed_items.append({**spec, **series})
            print(f"  [成功] {spec['label']} ({spec['symbol']}): {series['last_close']} ({series['chg_1d_pct']:+.2f}%)")
        else:
            print(f"  [略過] {spec['label']} ({spec['symbol']}) 無資料")

    tw_money = fetch_tw_money_supply()
    if tw_money is None:
        tw_money = load_previous_tw_money_supply()
        if tw_money is not None:
            print(f"  [備援] 沿用舊版台灣央行 M1B/M2 數據 ({tw_money.get('latest_month')})")

    fallback_stocks = {}
    for sym in DEFAULT_STOCKS:
        series = fetch_yahoo_series(sym)
        if series:
            fallback_stocks[sym] = series
            print(f"  [備援個股] {sym}: {series['last_close']} ({series['chg_1d_pct']:+.2f}%)")

    payload = {
        "updated_tw": now_tw.strftime("%Y-%m-%d %H:%M"),
        "fixed_items": fixed_items,
        "tw_money_supply": tw_money,
        "default_stocks": DEFAULT_STOCKS,
        "fallback_stocks": fallback_stocks,
    }
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"[完成] 已寫入 {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
